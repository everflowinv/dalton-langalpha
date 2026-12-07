"""Unit tests for deployment credentials admin API, auth matrix, store validation, and redaction.

Uses synthetic fixtures and ``unittest.mock.create_autospec`` exclusively.
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import create_autospec

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.dalton import auth as dalton_auth
from src.dalton import credentials as dalton_credentials
from src.dalton import settings as dalton_settings
from src.dalton.app import dalton_router
from src.dalton.auth import dispatch as auth_dispatch
from src.dalton.deployment_credentials import (
    auth as dc_auth,
    catalog as dc_catalog,
    hooks as dc_hooks,
    probes as dc_probes,
    snapshot as dc_snapshot,
    store as dc_store,
    worker_status as dc_worker_status,
)
from src.dalton.deployment_credentials.catalog import (
    BATCH1_FIELD_SPECS,
    DaltonDeploymentFieldSpec,
)
from src.dalton.deployment_credentials.redirect_uri import google_redirect_uri_eligible
from src.dalton.integrations.constants import (
    FEISHU_INTEGRATION_EVENTS_PATH,
    FEISHU_OAUTH_CALLBACK_PATH,
    GOOGLE_OAUTH_CALLBACK_PATH,
    build_feishu_integration_events_url,
    build_integration_redirect_uri,
)
from src.server.services import vault_invalidation
from src.server.services.setup_settings import apply as setup_apply
from src.server.services.setup_settings import environment as setup_env
from src.server.services.setup_settings import follow as setup_follow
from src.server.services.setup_settings.catalog import key_specs
from src.server.utils.secret_redactor import SecretRedactor

from ptc_agent.config import file_utils as ptc_file_utils

_ORIG_CREATE_PROBE_HTTP_CLIENT = dc_probes.create_probe_http_client
_ORIG_PIN_PUBLIC_URL = dc_probes.pin_public_url
_ORIG_PINNED_STREAM_CLIENT = dc_probes.pinned_stream_client
_ORIG_SETUP_REFRESH = setup_apply.refresh
_ORIG_PUBLISH_CHANGED = setup_follow.publish_changed
_ORIG_LOAD_AGENT_CONFIG = ptc_file_utils.load_agent_config
_ORIG_GET_DB_CONNECTION = dc_store.get_db_connection
_ORIG_GET_CACHE_CLIENT = dc_worker_status.get_cache_client
_ORIG_GET_WORKER_ID = dc_worker_status.get_worker_id

ENDPOINT = "/api/v1/dalton/deployment-settings"

FAKE_GOOGLE_SECRET = "test-secret-not-real-google-0001"
FAKE_FEISHU_SECRET = "test-secret-not-real-feishu-0002"
FAKE_ENCRYPT_KEY = "test-secret-not-real-encrypt-0003"
FAKE_VERIFY_TOKEN = "test-secret-not-real-verify-0004"
ALL_FAKE_SECRETS = (
    FAKE_GOOGLE_SECRET,
    FAKE_FEISHU_SECRET,
    FAKE_ENCRYPT_KEY,
    FAKE_VERIFY_TOKEN,
)


class _FakeEncryptedStore:
    """In-memory stand-in for Postgres deployment_settings + meta + audit tables."""

    def __init__(
        self,
        *,
        revision: int = 0,
        rows: dict[str, str] | None = None,
        cloud_computers: dict[str, int] | None = None,
        embedding_metadata: dict[str, Any] | None = None,
    ) -> None:
        self.revision = revision
        self.rows: dict[str, str] = dict(rows or {})
        self.cloud_computers: dict[str, int] = dict(cloud_computers or {})
        self.embedding_metadata: dict[str, Any] | None = (
            dict(embedding_metadata) if embedding_metadata is not None else None
        )
        self.updated_at: dict[str, datetime] = {
            k: datetime(2026, 11, 26, 12, 0, tzinfo=UTC) for k in self.rows
        }
        self.audit_rows: list[tuple[Any, ...]] = []
        self.executed_sql: list[str] = []

    def make_get_db_connection(self):
        store = self

        class _FakeCursor:
            def __init__(self) -> None:
                self._next_one: Any = None
                self._next_all: list[Any] = []

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def execute(self, sql: str, params: Any = None) -> None:
                store.executed_sql.append(sql)
                norm = " ".join(sql.split()).lower()
                assert "user_vault_secrets" not in norm, "Batch 1 must never touch user_vault_secrets"
                if "pg_advisory_xact_lock" in norm:
                    self._next_one = (None,)
                elif "from computers" in norm:
                    self._next_all = [
                        (k, int(v)) for k, v in sorted(store.cloud_computers.items()) if int(v) > 0
                    ]
                elif "select revision from dalton_deployment_settings_meta" in norm:
                    self._next_one = (store.revision,)
                elif "select name, updated_at from deployment_settings" in norm:
                    self._next_all = [
                        (k, store.updated_at[k]) for k in sorted(store.rows)
                    ]
                elif "select name from deployment_settings" in norm:
                    self._next_all = [(k,) for k in sorted(store.rows)]
                elif "select pgp_sym_decrypt" in norm:
                    name = params[1]
                    self._next_one = (store.rows[name],) if name in store.rows else None
                elif "insert into deployment_settings" in norm:
                    name, plaintext, _enc_key = params
                    store.rows[name] = plaintext
                    store.updated_at[name] = datetime.now(UTC)
                elif "delete from deployment_settings" in norm:
                    name = params[0]
                    store.rows.pop(name, None)
                    store.updated_at.pop(name, None)
                elif "update dalton_deployment_settings_meta" in norm:
                    store.revision = int(params[0])
                elif "insert into dalton_deployment_settings_audit" in norm:
                    store.audit_rows.append(tuple(params))
                elif "from dalton_embedding_metadata" in norm:
                    if store.embedding_metadata is not None and (
                        not params or store.embedding_metadata.get("scope") == params[0]
                    ):
                        self._next_one = dict(store.embedding_metadata)
                    else:
                        self._next_one = None

            async def fetchone(self) -> Any:
                return self._next_one

            async def fetchall(self) -> list[Any]:
                return list(self._next_all)

        class _FakeConn:
            def cursor(self, **_kwargs):
                return _FakeCursor()

            @asynccontextmanager
            async def transaction(self):
                yield

        @asynccontextmanager
        async def _get_db_connection(conn=None):
            yield conn if conn is not None else _FakeConn()

        return _get_db_connection


def _install_fake_worker_redis(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[dict[str, str], Any, Any]:
    """Install a per-test in-memory autospec Redis hash for worker applied-state aggregation."""
    import redis.asyncio as aioredis
    from src.utils.cache.redis_cache import RedisCacheClient

    shared_hash: dict[str, str] = {}
    fake_redis = create_autospec(aioredis.Redis, instance=True)

    async def _hset(name: str, key: str, value: str) -> int:
        assert name == dc_worker_status.WORKER_APPLIED_HASH_KEY
        shared_hash[key] = value
        return 1

    async def _hgetall(name: str) -> dict[str, str]:
        assert name == dc_worker_status.WORKER_APPLIED_HASH_KEY
        return dict(shared_hash)

    async def _hdel(name: str, *keys: str) -> int:
        assert name == dc_worker_status.WORKER_APPLIED_HASH_KEY
        removed = 0
        for k in keys:
            if k in shared_hash:
                del shared_hash[k]
                removed += 1
        return removed

    async def _expire(name: str, ttl: int) -> bool:
        assert name == dc_worker_status.WORKER_APPLIED_HASH_KEY
        assert ttl > 0
        return True

    fake_redis.hset.side_effect = _hset
    fake_redis.hgetall.side_effect = _hgetall
    fake_redis.hdel.side_effect = _hdel
    fake_redis.expire.side_effect = _expire

    fake_cache = create_autospec(RedisCacheClient, instance=True)
    fake_cache.enabled = True
    fake_cache.client = fake_redis

    monkeypatch.setattr(
        dc_worker_status,
        "get_cache_client",
        create_autospec(_ORIG_GET_CACHE_CLIENT, return_value=fake_cache),
    )
    return shared_hash, fake_cache, fake_redis


_CONFTEST_MANAGED_ENV_KEYS = frozenset(
    {
        "LANGCHAIN_OPENAI_TCP_KEEPALIVE",
        "DALTON_COVERAGE_UNITS_ENABLED",
        "DALTON_BRIDGE_ENV_FILE",
        "DALTON_ALPHAENGINE_USAGE_FILE",
        "DALTON_ALPHAENGINE_CACHE_DB",
        "DALTON_BRIDGE_CACHE_DIR",
    }
)


@pytest.fixture(autouse=True)
def _clean_deployment_env(monkeypatch: pytest.MonkeyPatch):
    import os
    from src.dalton.services.team_model_catalog.compiled import (
        invalidate_compiled_catalog_cache,
    )
    from src.dalton.transcription_service import worker_registry as ts_worker_registry
    from src.llms.llm import LLM

    saved_environ = dict(os.environ)

    for key in (
        "DALTON_GOOGLE_OAUTH_CLIENT_ID",
        "DALTON_GOOGLE_OAUTH_CLIENT_SECRET",
        "DALTON_FEISHU_APP_ID",
        "DALTON_FEISHU_APP_SECRET",
        "DALTON_FEISHU_ENCRYPT_KEY",
        "DALTON_FEISHU_VERIFICATION_TOKEN",
        "PUBLIC_APP_URL",
        "DALTON_FRONTEND_URL",
        "FRONTEND_URL",
        "DALTON_PM_USER_IDS",
        "DALTON_PROFILE",
        "APP_ENV",
        "FMP_API_KEY",
        "SEC_USER_AGENT",
        "EDGAR_IDENTITY",
        "DALTON_SEC_USER_AGENT",
        "DALTON_DATA_TASK_SEC_USER_AGENT",
        "TAVILY_API_KEY",
        "SERPER_API_KEY",
        "EXA_API_KEY",
        "BOCHA_API_KEY",
        "PARALLEL_API_KEY",
        "DAYTONA_API_KEY",
        "E2B_API_KEY",
        "SANDBOX_PROVIDER",
        "BRAND_NAME",
        "DALTON_TIMEZONE",
        "DALTON_INVITE_EMAIL_DOMAIN",
        "DALTON_DISABLED_PROVIDERS",
        "DALTON_ASSIST_FALLBACK_MODEL",
        "DALTON_BUDGET_GATE",
        "DALTON_ARTIFACT_PUBLISHING_ENABLED",
        "DALTON_COLLEAGUE_DISPATCH_ENABLED",
        "DALTON_CAP_COLLEAGUE_SHARING",
        "DALTON_CAP_CONVERSATION_ARCHIVE",
        "DALTON_CAP_TRANSCRIPTION",
        "DALTON_TRANSCRIPTION_ENABLED",
        "DALTON_CAP_CHANNEL_GATEWAY",
        "DALTON_CAP_CHANNEL_FEISHU",
        "DALTON_CAP_CHANNEL_DISCORD",
        "DALTON_CAP_CHANNEL_WEIXIN",
        "DALTON_CAP_GOOGLE_CALENDAR",
        "DALTON_CAP_FEISHU_CALENDAR",
        "DALTON_CAP_FEISHU_MAIL",
        "DALTON_CAP_GOOGLE_GMAIL",
        "DALTON_CAP_RESEARCHDATA_BRIDGE",
        "CHANNEL_GATEWAY_URL",
        "DALTON_AUTH_MODE",
        "DALTON_ASR_WORKER_MODE",
        "DALTON_ASR_WORKER_FACTORY",
        "DALTON_ASR_FAKE_TEXT",
        "DALTON_ASR_FAKE_FAIL_CATEGORY",
        "DALTON_TRANSCRIPTION_TOKEN",
        "DALTON_ASR_STORAGE_ENDPOINT_URL",
        "DALTON_ASR_STORAGE_SIGNING_ENDPOINT_URL",
        "DALTON_ASR_STORAGE_BUCKET_NAME",
        "DALTON_ASR_STORAGE_ACCESS_KEY_ID",
        "DALTON_ASR_STORAGE_SECRET_ACCESS_KEY",
        "DALTON_ASR_STORAGE_KEY_PREFIX",
        "DALTON_WHISPER_API_BASE_URL",
        "DALTON_WHISPER_API_KEY",
        "DALTON_WHISPER_MODEL",
        "DALTON_WHISPER_RESPONSE_FORMAT",
        "DALTON_WHISPER_ALLOW_NO_AUTH",
        "DALTON_EMBEDDING_PROVIDER",
        "DALTON_EMBEDDING_MODEL",
        "DALTON_EMBEDDING_API_MODEL",
        "DALTON_EMBEDDING_API_KEY",
        "DALTON_EMBEDDING_DIMENSIONS",
        "DALTON_EMBEDDING_BASE_URL",
        "DALTON_EMBEDDING_TASK_TYPE_DOC",
        "DALTON_EMBEDDING_TASK_TYPE_QUERY",
        "DALTON_EMBED_MAX_CONCURRENCY",
        "SEED_ASR_APP_ID",
        "SEED_ASR_ACCESS_KEY",
        "SEED_ASR_RESOURCE_ID",
        "VOLC_TOS_AK",
        "VOLC_TOS_SK",
        "VOLC_TOS_BUCKET",
        "VOLC_TOS_ENDPOINT",
        "VOLC_TOS_REGION",
        "DALTON_OPERATOR_LLM_ENDPOINTS",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_API_BASE",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_API_URL",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "PLUGIN_MARKETPLACE_URL",
        "PLUGIN_MARKETPLACE_TOKEN",
        "APNS_KEY_ID",
        "APNS_TEAM_ID",
        "APNS_PRIVATE_KEY",
        "APNS_PRIVATE_KEY_PATH",
        "APNS_BUNDLE_IDS",
        "SENTRY_DSN",
        "SENTRY_ENVIRONMENT",
        "SENTRY_TRACES_SAMPLE_RATE",
        *dc_catalog.BATCH4_LLM_SECRET_ENV_NAMES,
    ):
        monkeypatch.delenv(key, raising=False)
    for k in list(os.environ):
        if dc_catalog.is_firecrawl_pool_key(k):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-byok-key-not-real-0123456789abcdef")
    monkeypatch.setattr(setup_env, "_at_start", None)
    monkeypatch.setattr(setup_apply, "_unapplied", set())
    monkeypatch.setattr(ts_worker_registry, "_WORKER_FACTORIES", {})
    monkeypatch.setattr(LLM, "_model_config", None)
    _install_fake_worker_redis(monkeypatch)
    key_specs.cache_clear()
    dalton_settings.get_dalton_config.cache_clear()
    dalton_settings._load_profile_dalton_raw.cache_clear()
    dalton_settings._load_profile_dalton_config.cache_clear()
    invalidate_compiled_catalog_cache()
    dc_catalog.invalidate_catalog_llm_specs_cache()
    ptc_file_utils.clear_config_cache()
    dc_snapshot.reset_active_snapshot_for_test()
    try:
        yield
    finally:
        # Undo monkeypatch explicitly BEFORE restoring direct os.environ mutations
        # (from setup_env.export / dc_hooks / setup_apply.refresh) so pytest's
        # monkeypatch teardown (which otherwise runs after module fixtures due to
        # conftest autouse fixtures requesting monkeypatch) cannot re-apply leaked keys.
        monkeypatch.undo()
        for k in list(os.environ):
            if k not in saved_environ:
                os.environ.pop(k, None)
        for k, v in saved_environ.items():
            if k in _CONFTEST_MANAGED_ENV_KEYS:
                continue
            if os.environ.get(k) != v:
                os.environ[k] = v
        dc_snapshot.reset_active_snapshot_for_test()
        key_specs.cache_clear()
        dalton_settings.get_dalton_config.cache_clear()
        dalton_settings._load_profile_dalton_raw.cache_clear()
        dalton_settings._load_profile_dalton_config.cache_clear()
        invalidate_compiled_catalog_cache()
        dc_catalog.invalidate_catalog_llm_specs_cache()
        ptc_file_utils.clear_config_cache()


def _make_client() -> TestClient:
    app = FastAPI()
    app.include_router(dalton_router)
    return TestClient(app)


def _patch_local_admin(monkeypatch: pytest.MonkeyPatch, *, user_id: str = "admin-1", is_admin: bool = True) -> None:
    monkeypatch.setenv("DALTON_AUTH_MODE", "local")
    monkeypatch.setattr(
        dc_auth,
        "dispatch_oss_user_id",
        create_autospec(auth_dispatch.dispatch_oss_user_id, return_value=user_id),
    )
    if is_admin:
        monkeypatch.setattr(
            dc_auth,
            "require_catalog_admin_async",
            create_autospec(dalton_credentials.require_catalog_admin_async, return_value=None),
        )
    else:
        monkeypatch.setattr(
            dc_auth,
            "require_catalog_admin_async",
            create_autospec(
                dalton_credentials.require_catalog_admin_async,
                side_effect=HTTPException(status_code=403, detail="Admin required"),
            ),
        )


def _assert_no_secrets_leaked(text: str) -> None:
    for secret in ALL_FAKE_SECRETS:
        assert secret not in text, "Test secret leaked into response or logs"


class TestAuthMatrix:
    def test_oss_mode_service_token_and_cli_token_rejected_403(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = _make_client()

        # 1. DALTON_AUTH_MODE=oss -> 403 login_mode_required
        monkeypatch.setenv("DALTON_AUTH_MODE", "oss")
        res_oss = client.get(ENDPOINT)
        assert res_oss.status_code == 403
        assert res_oss.json()["detail"]["code"] == "login_mode_required"

        # 2. X-Service-Token -> 403 session_auth_required even in local mode
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        res_svc = client.get(ENDPOINT, headers={"X-Service-Token": "s" * 40})
        assert res_svc.status_code == 403
        assert res_svc.json()["detail"]["code"] == "session_auth_required"

        # 2b. Admin JWT + empty X-Service-Token header -> 403 session_auth_required
        _patch_local_admin(monkeypatch, user_id="local-admin-empty-svc", is_admin=True)
        res_empty_svc = client.get(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt", "X-Service-Token": ""},
        )
        assert res_empty_svc.status_code == 403
        assert res_empty_svc.json()["detail"]["code"] == "session_auth_required"

        # 3. Computer CLI token (lac1_* / lac1.) -> 403 session_auth_required
        for cli_tok in ("lac1_abc1234567890", "lac1.abc1234567890"):
            res_cli = client.get(ENDPOINT, headers={"Authorization": f"Bearer {cli_tok}"})
            assert res_cli.status_code == 403
            assert res_cli.json()["detail"]["code"] == "session_auth_required"

    def test_local_and_supabase_admin_vs_member_and_db_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_db = _FakeEncryptedStore()
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        client = _make_client()

        # Local admin -> 200
        _patch_local_admin(monkeypatch, user_id="local-admin-1", is_admin=True)
        assert client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"}).status_code == 200

        # Local member -> 403
        _patch_local_admin(monkeypatch, user_id="local-member-1", is_admin=False)
        assert client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"}).status_code == 403

        # Local role DB error -> 503 fail-closed
        monkeypatch.setattr(
            dc_auth,
            "require_catalog_admin_async",
            create_autospec(
                dalton_credentials.require_catalog_admin_async,
                side_effect=HTTPException(status_code=503, detail="DB unavailable"),
            ),
        )
        assert client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"}).status_code == 503

        # Supabase admin vs regular member
        monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
        monkeypatch.setenv("DALTON_PM_USER_IDS", "pm-admin-1")
        from tests.unit.dalton.conftest import wire_db_roster_doubles

        wire_db_roster_doubles(
            monkeypatch,
            roles_by_id={"pm-admin-1": "admin", "regular-member-2": "internal"},
            holder_user_id="pm-admin-1",
            patch_members_db=False,
        )

        class _SupaUser:
            def __init__(self, uid: str) -> None:
                self.user_id = uid

        monkeypatch.setattr(
            dc_auth,
            "verify_dalton_bearer",
            create_autospec(
                dalton_auth.verify_dalton_bearer,
                return_value=_SupaUser("pm-admin-1"),
            ),
        )
        assert client.get(ENDPOINT, headers={"Authorization": "Bearer supa-jwt"}).status_code == 200

        monkeypatch.setattr(
            dc_auth,
            "verify_dalton_bearer",
            create_autospec(
                dalton_auth.verify_dalton_bearer,
                return_value=_SupaUser("regular-member-2"),
            ),
        )
        assert client.get(ENDPOINT, headers={"Authorization": "Bearer supa-jwt"}).status_code == 403


class TestReadWriteValidationAndConflicts:
    def test_six_b1_fields_roundtrip_callbacks_zero_secret_echo_and_zero_vault_writes(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        fake_db = _FakeEncryptedStore()
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        monkeypatch.setattr(
            setup_apply,
            "refresh",
            create_autospec(setup_apply.refresh, return_value={}),
        )
        monkeypatch.setattr(
            setup_follow,
            "publish_changed",
            create_autospec(setup_follow.publish_changed, return_value=None),
        )
        monkeypatch.setenv("PUBLIC_APP_URL", "https://research.example.com")
        _patch_local_admin(monkeypatch)

        client = _make_client()

        with caplog.at_level(logging.DEBUG):
            get0 = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
            assert get0.status_code == 200
            data0 = get0.json()
            assert data0["revision"] == 0
            assert data0["redirect_uris"]["google"] == build_integration_redirect_uri("google")
            assert data0["redirect_uris"]["feishu"] == build_integration_redirect_uri("feishu")
            assert data0["redirect_uris"]["google"] == f"https://research.example.com{GOOGLE_OAUTH_CALLBACK_PATH}"
            assert data0["redirect_uris"]["feishu"] == f"https://research.example.com{FEISHU_OAUTH_CALLBACK_PATH}"
            assert data0["feishu_events_url"] == build_feishu_integration_events_url()
            assert data0["feishu_events_url"] == f"https://research.example.com{FEISHU_INTEGRATION_EVENTS_PATH}"
            assert data0["google_redirect_uri_eligible"] is True
            assert data0["google_redirect_uri_reason"] is None
            assert len([f for f in data0["fields"] if f["batch"] == 1]) == 10
            # Everflow with DEFAULT_MAX_BATCH == 4:
            # 10 B1 (6 creds + 4 personal connector caps) + 25 B2 (excludes Core-only DALTON_INVITE_EMAIL_DOMAIN) + 17 B3
            # + 13 default active LLM + 1 archive cap + 8 embedding (archive default ON in Everflow)
            # + 1 transcription cap = 75
            assert len(data0["fields"]) == 75
            assert all(f["owner_enabled"] is True and isinstance(f["owner"], dict) for f in data0["fields"])

            # Write all 6 B1 credentials in one atomic request
            put1 = client.put(
                ENDPOINT,
                headers={"Authorization": "Bearer local-jwt"},
                json={
                    "expected_revision": 0,
                    "values": {
                        "DALTON_GOOGLE_OAUTH_CLIENT_ID": "g-cid-1",
                        "DALTON_GOOGLE_OAUTH_CLIENT_SECRET": FAKE_GOOGLE_SECRET,
                        "DALTON_FEISHU_APP_ID": "cli_feishu_1",
                        "DALTON_FEISHU_APP_SECRET": FAKE_FEISHU_SECRET,
                        "DALTON_FEISHU_ENCRYPT_KEY": FAKE_ENCRYPT_KEY,
                        "DALTON_FEISHU_VERIFICATION_TOKEN": FAKE_VERIFY_TOKEN,
                    },
                },
            )
            assert put1.status_code == 200
            assert put1.json()["revision"] == 1
            assert put1.json()["pending_apply"] is False
            assert put1.json()["warnings"] == []
            _assert_no_secrets_leaked(put1.text)

            # Read back: non-secrets echo value, secrets omit value & show configured=True
            get1 = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
            assert get1.status_code == 200
            _assert_no_secrets_leaked(get1.text)
            by_name = {f["name"]: f for f in get1.json()["fields"]}
            assert by_name["DALTON_GOOGLE_OAUTH_CLIENT_ID"]["value"] == "g-cid-1"
            assert by_name["DALTON_FEISHU_APP_ID"]["value"] == "cli_feishu_1"
            for secret_name in (
                "DALTON_GOOGLE_OAUTH_CLIENT_SECRET",
                "DALTON_FEISHU_APP_SECRET",
                "DALTON_FEISHU_ENCRYPT_KEY",
                "DALTON_FEISHU_VERIFICATION_TOKEN",
            ):
                assert by_name[secret_name]["configured"] is True
                assert by_name[secret_name]["source"] == "saved"
                assert "value" not in by_name[secret_name]

        _assert_no_secrets_leaked(caplog.text)
        # Confirm zero SQL touched user_vault_secrets
        assert all("user_vault_secrets" not in sql.lower() for sql in fake_db.executed_sql)

    def test_unknown_setting_half_group_and_sanitized_422_errors(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        fake_db = _FakeEncryptedStore()
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        client = _make_client()

        with caplog.at_level(logging.DEBUG):
            # 1. Unknown setting -> 422 unknown_setting masked as _unknown without echoing key or value
            r_unknown = client.put(
                ENDPOINT,
                headers={"Authorization": "Bearer local-jwt"},
                json={"expected_revision": 0, "values": {"OPENAI_BASE_URL": FAKE_GOOGLE_SECRET}},
            )
            assert r_unknown.status_code == 422
            assert r_unknown.json() == {
                "code": "validation_error",
                "errors": [{"setting_name": "_unknown", "reason": "unknown_setting"}],
            }
            assert "OPENAI_BASE_URL" not in r_unknown.text
            _assert_no_secrets_leaked(r_unknown.text)

            # 1b. Secret-like unknown key in values and at top level -> masked as _unknown
            secret_like_key = "test-secret-not-real-0009"
            r_unknown_val_key = client.put(
                ENDPOINT,
                headers={"Authorization": "Bearer local-jwt"},
                json={"expected_revision": 0, "values": {secret_like_key: "placeholder"}},
            )
            assert r_unknown_val_key.status_code == 422
            assert secret_like_key not in r_unknown_val_key.text
            assert r_unknown_val_key.json() == {
                "code": "validation_error",
                "errors": [{"setting_name": "_unknown", "reason": "unknown_setting"}],
            }

            r_unknown_top_key = client.put(
                ENDPOINT,
                headers={"Authorization": "Bearer local-jwt"},
                json={"expected_revision": 0, "values": {}, secret_like_key: "placeholder"},
            )
            assert r_unknown_top_key.status_code == 422
            assert secret_like_key not in r_unknown_top_key.text
            assert r_unknown_top_key.json() == {
                "code": "validation_error",
                "errors": [{"setting_name": "_unknown", "reason": "unknown_setting"}],
            }

            # 1c. Malformed JSON -> 422 with _body
            r_malformed = client.put(
                ENDPOINT,
                headers={
                    "Authorization": "Bearer local-jwt",
                    "Content-Type": "application/json",
                },
                content="{not-json",
            )
            assert r_malformed.status_code == 422
            assert r_malformed.json()["code"] == "validation_error"
            assert all(e["setting_name"] == "_body" for e in r_malformed.json()["errors"])

            # 2. Half pair for pair_required=True google_oauth -> 422 incomplete_credential_group
            r_half = client.put(
                ENDPOINT,
                headers={"Authorization": "Bearer local-jwt"},
                json={
                    "expected_revision": 0,
                    "values": {"DALTON_GOOGLE_OAUTH_CLIENT_SECRET": FAKE_GOOGLE_SECRET},
                },
            )
            assert r_half.status_code == 422
            assert r_half.json() == {
                "code": "validation_error",
                "errors": [
                    {
                        "setting_name": "DALTON_GOOGLE_OAUTH_CLIENT_ID",
                        "reason": "incomplete_credential_group",
                    }
                ],
            }
            _assert_no_secrets_leaked(r_half.text)

            # 3. Overlong & non-printable values -> 422 without raw input echo
            r_bad = client.put(
                ENDPOINT,
                headers={"Authorization": "Bearer local-jwt"},
                json={
                    "expected_revision": 0,
                    "values": {
                        "DALTON_FEISHU_ENCRYPT_KEY": FAKE_ENCRYPT_KEY + "x" * 5000,
                        "DALTON_FEISHU_VERIFICATION_TOKEN": f"{FAKE_VERIFY_TOKEN}\nnewline",
                    },
                },
            )
            assert r_bad.status_code == 422
            reasons = {e["setting_name"]: e["reason"] for e in r_bad.json()["errors"]}
            assert reasons == {
                "DALTON_FEISHU_ENCRYPT_KEY": "value_too_long",
                "DALTON_FEISHU_VERIFICATION_TOKEN": "non_printable",
            }
            _assert_no_secrets_leaked(r_bad.text)

            # 4. Extra top-level Pydantic field -> sanitized 422 with _unknown and zero raw input
            r_extra = client.put(
                ENDPOINT,
                headers={"Authorization": "Bearer local-jwt"},
                json={
                    "expected_revision": 0,
                    "values": {},
                    "unexpected_secret_field": FAKE_FEISHU_SECRET,
                },
            )
            assert r_extra.status_code == 422
            assert r_extra.json() == {
                "code": "validation_error",
                "errors": [{"setting_name": "_unknown", "reason": "unknown_setting"}],
            }
            assert "unexpected_secret_field" not in r_extra.text
            assert "input" not in r_extra.text
            _assert_no_secrets_leaked(r_extra.text)

            # 5. Internal whitespace in credential-group value -> 422 non_printable, revision unchanged
            r_ws = client.put(
                ENDPOINT,
                headers={"Authorization": "Bearer local-jwt"},
                json={
                    "expected_revision": 0,
                    "values": {
                        "DALTON_FEISHU_APP_ID": "cli_feishu_ws_1",
                        "DALTON_FEISHU_APP_SECRET": "abc def",
                    },
                },
            )
            assert r_ws.status_code == 422
            assert r_ws.json() == {
                "code": "validation_error",
                "errors": [{"setting_name": "DALTON_FEISHU_APP_SECRET", "reason": "non_printable"}],
            }
            assert "abc def" not in r_ws.text
            assert fake_db.revision == 0

        _assert_no_secrets_leaked(caplog.text)

    def test_tristate_boolean_write_true_false_and_delete(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        temp_bool = DaltonDeploymentFieldSpec(
            name="DALTON_CAP_TEMP_TEST_FLAG",
            group="capabilities",
            provider="dalton",
            section="general",
            label_zh="临时布尔测试",
            label_en="Temp Bool Test",
            secret=False,
            credential_group=None,
            input_kind="boolean",
            batch=1,
        )
        monkeypatch.setattr(dc_catalog, "_ACTIVE_FIELD_SPECS", (*BATCH1_FIELD_SPECS, temp_bool))
        fake_db = _FakeEncryptedStore()
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        monkeypatch.setattr(
            setup_apply,
            "refresh",
            create_autospec(setup_apply.refresh, return_value={}),
        )
        monkeypatch.setattr(
            setup_follow,
            "publish_changed",
            create_autospec(setup_follow.publish_changed, return_value=None),
        )
        _patch_local_admin(monkeypatch)
        client = _make_client()

        # Enable -> stores "true"
        r1 = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={"expected_revision": 0, "values": {"DALTON_CAP_TEMP_TEST_FLAG": "true"}},
        )
        assert r1.status_code == 200
        assert fake_db.rows["DALTON_CAP_TEMP_TEST_FLAG"] == "true"

        # Disable -> stores explicit "false" (does NOT delete row)
        r2 = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={"expected_revision": 1, "values": {"DALTON_CAP_TEMP_TEST_FLAG": "false"}},
        )
        assert r2.status_code == 200
        assert fake_db.rows["DALTON_CAP_TEMP_TEST_FLAG"] == "false"

        # Restore default -> null executes DELETE
        r3 = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={"expected_revision": 2, "values": {"DALTON_CAP_TEMP_TEST_FLAG": None}},
        )
        assert r3.status_code == 200
        assert "DALTON_CAP_TEMP_TEST_FLAG" not in fake_db.rows
        assert [row[3] for row in fake_db.audit_rows] == ["set", "rotate", "clear"]

    def test_personal_connector_capability_switches_get_put_and_restore_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """All 4 personal connector switches appear in GET and support tri-state PUT + restore default across Core and Everflow."""
        from src.dalton.capabilities import CapabilityId, has_capability

        connector_caps = (
            ("DALTON_CAP_GOOGLE_CALENDAR", CapabilityId.GOOGLE_CALENDAR),
            ("DALTON_CAP_GOOGLE_GMAIL", CapabilityId.GOOGLE_GMAIL),
            ("DALTON_CAP_FEISHU_CALENDAR", CapabilityId.FEISHU_CALENDAR),
            ("DALTON_CAP_FEISHU_MAIL", CapabilityId.FEISHU_MAIL),
        )
        fake_db = _FakeEncryptedStore()
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        monkeypatch.setattr(setup_env, "_at_start", {})
        key_specs.cache_clear()

        async def _apply_export() -> set[str]:
            return setup_env.export(fake_db.rows)

        monkeypatch.setattr(
            setup_apply,
            "refresh",
            create_autospec(_ORIG_SETUP_REFRESH, side_effect=_apply_export),
        )
        monkeypatch.setattr(
            setup_follow,
            "publish_changed",
            create_autospec(_ORIG_PUBLISH_CHANGED, return_value=None),
        )
        _patch_local_admin(monkeypatch)
        client = _make_client()

        # 1. Core profile: all 4 switches present, default OFF, owner=platform;
        # Google OAuth & Feishu event credentials remain visible, writable, and probable even while switches are OFF.
        monkeypatch.setenv("DALTON_PROFILE", "core")
        g_core = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g_core.status_code == 200
        core_by_name = {f["name"]: f for f in g_core.json()["fields"]}
        for env_key, cap_id in connector_caps:
            assert env_key in core_by_name
            field = core_by_name[env_key]
            assert field["input_kind"] == "boolean"
            assert field["secret"] is False
            assert field["owner"] == {"kind": "platform"}
            assert field["source"] == "unset"
            assert field["effective_value"] is False
            assert has_capability(cap_id) is False
        for cred_key in (
            "DALTON_GOOGLE_OAUTH_CLIENT_ID",
            "DALTON_GOOGLE_OAUTH_CLIENT_SECRET",
            "DALTON_FEISHU_ENCRYPT_KEY",
            "DALTON_FEISHU_VERIFICATION_TOKEN",
        ):
            assert cred_key in core_by_name
            assert core_by_name[cred_key]["owner_enabled"] is True

        # Writing Google OAuth and Feishu event credentials succeeds with all 4 switches OFF (no 422 owner_disabled)
        r_save_creds_off = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 0,
                "values": {
                    "DALTON_GOOGLE_OAUTH_CLIENT_ID": "12345.apps.googleusercontent.com",
                    "DALTON_GOOGLE_OAUTH_CLIENT_SECRET": "GOCSPX-core-off-secret-0001",
                    "DALTON_FEISHU_ENCRYPT_KEY": "feishu-enc-off-0001",
                    "DALTON_FEISHU_VERIFICATION_TOKEN": "feishu-ver-off-0001",
                },
            },
        )
        assert r_save_creds_off.status_code == 200
        assert fake_db.rows["DALTON_GOOGLE_OAUTH_CLIENT_ID"] == "12345.apps.googleusercontent.com"
        assert fake_db.rows["DALTON_FEISHU_ENCRYPT_KEY"] == "feishu-enc-off-0001"
        assert os.environ.get("DALTON_GOOGLE_OAUTH_CLIENT_ID") == "12345.apps.googleusercontent.com"
        assert os.environ.get("DALTON_FEISHU_ENCRYPT_KEY") == "feishu-enc-off-0001"

        # Probing google_oauth succeeds with all 4 switches OFF and no capability_drafts
        google_probe_spy = create_autospec(
            dc_probes.probe_google_oauth,
            return_value=dc_probes.ProbeResult(
                ok=True,
                network_reachable=True,
                credentials_valid=True,
                verdict="valid",
                detail_code="google_oauth_verified",
            ),
        )
        monkeypatch.setattr(dc_probes, "probe_google_oauth", google_probe_spy)
        r_probe_off = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "target": "google_oauth",
                "values": {
                    "DALTON_GOOGLE_OAUTH_CLIENT_ID": "12345.apps.googleusercontent.com",
                    "DALTON_GOOGLE_OAUTH_CLIENT_SECRET": "GOCSPX-core-off-secret-0001",
                },
            },
        )
        assert r_probe_off.status_code == 200
        assert r_probe_off.json()["ok"] is True

        # Enable DALTON_CAP_GOOGLE_CALENDAR on Core -> saved="true", effective_value=True
        r_enable = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 1,
                "values": {"DALTON_CAP_GOOGLE_CALENDAR": "true"},
            },
        )
        assert r_enable.status_code == 200
        assert fake_db.rows["DALTON_CAP_GOOGLE_CALENDAR"] == "true"
        g_core_on = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g_core_on.status_code == 200
        core_on_by_name = {f["name"]: f for f in g_core_on.json()["fields"]}
        assert core_on_by_name["DALTON_CAP_GOOGLE_CALENDAR"]["source"] == "saved"
        assert core_on_by_name["DALTON_CAP_GOOGLE_CALENDAR"]["effective_value"] is True
        assert has_capability(CapabilityId.GOOGLE_CALENDAR) is True
        assert "DALTON_GOOGLE_OAUTH_CLIENT_ID" in core_on_by_name

        # Restore default (None -> DELETE row) -> returns to Core default False while Google OAuth stays visible & exported
        r_reset_core = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 2,
                "values": {"DALTON_CAP_GOOGLE_CALENDAR": None},
            },
        )
        assert r_reset_core.status_code == 200
        assert "DALTON_CAP_GOOGLE_CALENDAR" not in fake_db.rows
        g_core_reset = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g_core_reset.status_code == 200
        core_reset_by_name = {f["name"]: f for f in g_core_reset.json()["fields"]}
        assert core_reset_by_name["DALTON_CAP_GOOGLE_CALENDAR"]["source"] == "unset"
        assert core_reset_by_name["DALTON_CAP_GOOGLE_CALENDAR"]["effective_value"] is False
        assert has_capability(CapabilityId.GOOGLE_CALENDAR) is False
        assert "DALTON_GOOGLE_OAUTH_CLIENT_ID" in core_reset_by_name
        assert os.environ.get("DALTON_GOOGLE_OAUTH_CLIENT_ID") == "12345.apps.googleusercontent.com"

        # 2. Everflow profile: all 4 switches default ON; explicit "false" persists while feishu_event stays visible & writable; restore returns True
        monkeypatch.setenv("DALTON_PROFILE", "everflow")
        g_ef = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g_ef.status_code == 200
        ef_by_name = {f["name"]: f for f in g_ef.json()["fields"]}
        for env_key, cap_id in connector_caps:
            assert ef_by_name[env_key]["source"] == "unset"
            assert ef_by_name[env_key]["effective_value"] is True
            assert has_capability(cap_id) is True
        assert "DALTON_FEISHU_ENCRYPT_KEY" in ef_by_name

        r_disable_feishu = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 3,
                "values": {
                    "DALTON_CAP_FEISHU_CALENDAR": "false",
                    "DALTON_CAP_FEISHU_MAIL": "false",
                },
            },
        )
        assert r_disable_feishu.status_code == 200
        assert fake_db.rows["DALTON_CAP_FEISHU_CALENDAR"] == "false"
        assert fake_db.rows["DALTON_CAP_FEISHU_MAIL"] == "false"
        g_ef_off = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        ef_off_by_name = {f["name"]: f for f in g_ef_off.json()["fields"]}
        assert ef_off_by_name["DALTON_CAP_FEISHU_CALENDAR"]["source"] == "saved"
        assert ef_off_by_name["DALTON_CAP_FEISHU_CALENDAR"]["effective_value"] is False
        assert ef_off_by_name["DALTON_CAP_FEISHU_MAIL"]["effective_value"] is False
        assert "DALTON_FEISHU_ENCRYPT_KEY" in ef_off_by_name
        assert "DALTON_FEISHU_VERIFICATION_TOKEN" in ef_off_by_name

        # Rotating Feishu event credentials while both Feishu personal switches are OFF still succeeds
        r_rotate_event_off = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 4,
                "values": {
                    "DALTON_FEISHU_ENCRYPT_KEY": "feishu-enc-off-0002",
                    "DALTON_FEISHU_VERIFICATION_TOKEN": "feishu-ver-off-0002",
                },
            },
        )
        assert r_rotate_event_off.status_code == 200
        assert fake_db.rows["DALTON_FEISHU_ENCRYPT_KEY"] == "feishu-enc-off-0002"

        r_reset_ef = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 5,
                "values": {
                    "DALTON_CAP_FEISHU_CALENDAR": None,
                    "DALTON_CAP_FEISHU_MAIL": None,
                },
            },
        )
        assert r_reset_ef.status_code == 200
        assert "DALTON_CAP_FEISHU_CALENDAR" not in fake_db.rows
        assert "DALTON_CAP_FEISHU_MAIL" not in fake_db.rows
        g_ef_reset = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        ef_reset_by_name = {f["name"]: f for f in g_ef_reset.json()["fields"]}
        assert ef_reset_by_name["DALTON_CAP_FEISHU_CALENDAR"]["source"] == "unset"
        assert ef_reset_by_name["DALTON_CAP_FEISHU_CALENDAR"]["effective_value"] is True
        assert ef_reset_by_name["DALTON_CAP_FEISHU_MAIL"]["effective_value"] is True
        assert "DALTON_FEISHU_ENCRYPT_KEY" in ef_reset_by_name

    def test_revision_conflict_env_locked_and_vault_readonly_or_error_vs_feishu_event(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake_db = _FakeEncryptedStore(revision=4)
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        monkeypatch.setattr(
            setup_apply,
            "refresh",
            create_autospec(setup_apply.refresh, return_value={}),
        )
        monkeypatch.setattr(
            setup_follow,
            "publish_changed",
            create_autospec(setup_follow.publish_changed, return_value=None),
        )
        _patch_local_admin(monkeypatch)
        client = _make_client()

        # Missing expected_revision -> 409 revision_conflict
        r_missing_rev = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={"values": {"DALTON_FEISHU_VERIFICATION_TOKEN": FAKE_VERIFY_TOKEN}},
        )
        assert r_missing_rev.status_code == 409
        assert r_missing_rev.json()["code"] == "revision_conflict"
        assert r_missing_rev.json()["current_revision"] == 4

        # Stale expected_revision -> 409 revision_conflict
        r_stale_rev = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 2,
                "values": {"DALTON_FEISHU_VERIFICATION_TOKEN": FAKE_VERIFY_TOKEN},
            },
        )
        assert r_stale_rev.status_code == 409
        assert r_stale_rev.json()["code"] == "revision_conflict"

        # env_locked: setting one key in google_oauth locks the whole group (409 env_locked)
        monkeypatch.setenv("DALTON_GOOGLE_OAUTH_CLIENT_ID", "env-g-id")
        monkeypatch.setattr(setup_env, "_at_start", None)
        r_env = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 4,
                "values": {
                    "DALTON_GOOGLE_OAUTH_CLIENT_ID": "new-id",
                    "DALTON_GOOGLE_OAUTH_CLIENT_SECRET": FAKE_GOOGLE_SECRET,
                },
            },
        )
        assert r_env.status_code == 409
        assert r_env.json()["code"] == "env_locked"

        # Step 3a: feishu_app is unlocked (env > saved > unset) and writable via web UI
        g_unset = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g_unset.status_code == 200
        _assert_no_secrets_leaked(g_unset.text)
        unset_fields = {f["name"]: f for f in g_unset.json()["fields"]}
        assert unset_fields["DALTON_FEISHU_APP_ID"]["source"] == "unset"
        assert unset_fields["DALTON_FEISHU_APP_ID"]["readonly"] is False
        assert unset_fields["DALTON_FEISHU_APP_SECRET"]["source"] == "unset"
        assert "value" not in unset_fields["DALTON_FEISHU_APP_SECRET"]

        r_feishu_put = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 4,
                "values": {
                    "DALTON_FEISHU_APP_ID": "cli_saved_unlocked",
                    "DALTON_FEISHU_APP_SECRET": FAKE_FEISHU_SECRET,
                },
            },
        )
        assert r_feishu_put.status_code == 200
        assert r_feishu_put.json()["revision"] == 5

        g_saved = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g_saved.status_code == 200
        _assert_no_secrets_leaked(g_saved.text)
        saved_fields = {f["name"]: f for f in g_saved.json()["fields"]}
        assert saved_fields["DALTON_FEISHU_APP_ID"]["source"] == "saved"
        assert saved_fields["DALTON_FEISHU_APP_ID"]["readonly"] is False
        assert saved_fields["DALTON_FEISHU_APP_ID"]["value"] == "cli_saved_unlocked"
        assert saved_fields["DALTON_FEISHU_APP_SECRET"]["source"] == "saved"
        assert "value" not in saved_fields["DALTON_FEISHU_APP_SECRET"]

        # feishu_event remains independently writable
        r_evt = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 5,
                "values": {"DALTON_FEISHU_VERIFICATION_TOKEN": FAKE_VERIFY_TOKEN},
            },
        )
        assert r_evt.status_code == 200
        assert r_evt.json()["revision"] == 6

        r_evt2 = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 6,
                "values": {"DALTON_FEISHU_ENCRYPT_KEY": FAKE_ENCRYPT_KEY},
            },
        )
        assert r_evt2.status_code == 200
        assert r_evt2.json()["revision"] == 7

    def test_post_commit_refresh_failure_returns_200_pending_apply_and_still_publishes(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        fake_db = _FakeEncryptedStore(revision=0)
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        refresh_mock = create_autospec(
            setup_apply.refresh,
            side_effect=RuntimeError(f"boom {FAKE_VERIFY_TOKEN}"),
        )
        publish_mock = create_autospec(setup_follow.publish_changed, return_value=None)
        monkeypatch.setattr(setup_apply, "refresh", refresh_mock)
        monkeypatch.setattr(setup_follow, "publish_changed", publish_mock)
        _patch_local_admin(monkeypatch)
        client = _make_client()

        with caplog.at_level(logging.DEBUG):
            res = client.put(
                ENDPOINT,
                headers={"Authorization": "Bearer local-jwt"},
                json={
                    "expected_revision": 0,
                    "values": {"DALTON_FEISHU_VERIFICATION_TOKEN": FAKE_VERIFY_TOKEN},
                },
            )
        assert res.status_code == 200
        assert res.json() == {
            "revision": 1,
            "changed": ["DALTON_FEISHU_VERIFICATION_TOKEN"],
            "pending_apply": True,
            "warnings": ["local_refresh_deferred"],
        }
        refresh_mock.assert_awaited_once()
        publish_mock.assert_awaited_once()
        _assert_no_secrets_leaked(res.text)
        _assert_no_secrets_leaked(caplog.text)


class TestRedirectUriRedactionAndVaultHooks:
    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://research.example.com", (True, None)),
            ("https://dalton.corp.example.co.uk/api", (True, None)),
            ("http://localhost:8088", (True, None)),
            ("http://localhost", (True, None)),
            ("http://127.0.0.1:8088", (True, None)),
            ("https://192.168.1.10", (False, "raw_ip_not_allowed")),
            ("http://10.0.0.5:8088", (False, "raw_ip_not_allowed")),
            ("https://[::1]:8088", (False, "raw_ip_not_allowed")),
            ("https://dalton.internal", (False, "private_tld_not_allowed")),
            ("https://dalton.local", (False, "private_tld_not_allowed")),
            ("http://research.example.com", (False, "https_required")),
            ("", (False, "https_required")),
        ],
    )
    def test_google_redirect_uri_eligible_reason_codes(
        self, url: str, expected: tuple[bool, str | None]
    ) -> None:
        assert google_redirect_uri_eligible(url) == expected

    def test_four_new_secrets_scrubbed_by_secret_redactor_and_redact_managed_tokens(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        dc_snapshot.set_active_snapshot(
            dc_snapshot.build_snapshot(
                1,
                {
                    "DALTON_GOOGLE_OAUTH_CLIENT_SECRET": FAKE_GOOGLE_SECRET,
                    "DALTON_FEISHU_APP_SECRET": FAKE_FEISHU_SECRET,
                    "DALTON_FEISHU_ENCRYPT_KEY": FAKE_ENCRYPT_KEY,
                    "DALTON_FEISHU_VERIFICATION_TOKEN": FAKE_VERIFY_TOKEN,
                },
            )
        )
        payload = (
            f"g={FAKE_GOOGLE_SECRET} f={FAKE_FEISHU_SECRET} "
            f"e={FAKE_ENCRYPT_KEY} v={FAKE_VERIFY_TOKEN}"
        )

        # redact_managed_tokens scrubs all 4
        redacted_tokens = dalton_settings.redact_managed_tokens(payload)
        _assert_no_secrets_leaked(redacted_tokens)

        # SecretRedactor scrubs all 4 dynamically even if instantiated before snapshot update
        redactor = SecretRedactor()
        redacted_text = redactor.redact(payload)
        _assert_no_secrets_leaked(redacted_text)
        assert "[REDACTED:DALTON_GOOGLE_OAUTH_CLIENT_SECRET]" in redacted_text
        assert "[REDACTED:DALTON_FEISHU_APP_SECRET]" in redacted_text
        assert "[REDACTED:DALTON_FEISHU_ENCRYPT_KEY]" in redacted_text
        assert "[REDACTED:DALTON_FEISHU_VERIFICATION_TOKEN]" in redacted_text

        # Saved snapshot Feishu App Secret & Discord Bot Token are scrubbed by both redactors
        saved_feishu_secret = "test-secret-not-real-saved-only-0010"
        saved_discord_token = "test-secret-not-real-discord-tok-0011"
        dc_snapshot.set_active_snapshot(
            dc_snapshot.build_snapshot(
                2,
                {
                    "DALTON_FEISHU_APP_ID": "cli_saved_only_id",
                    "DALTON_FEISHU_APP_SECRET": saved_feishu_secret,
                    "DALTON_DISCORD_BOT_TOKEN": saved_discord_token,
                },
            )
        )
        saved_payload = (
            f"app=cli_saved_only_id sec={saved_feishu_secret} bot={saved_discord_token}"
        )
        redacted_saved_tokens = dalton_settings.redact_managed_tokens(saved_payload)
        assert saved_feishu_secret not in redacted_saved_tokens
        assert saved_discord_token not in redacted_saved_tokens
        assert "cli_saved_only_id" in redacted_saved_tokens

        redacted_saved_text = redactor.redact(saved_payload)
        assert saved_feishu_secret not in redacted_saved_text
        assert saved_discord_token not in redacted_saved_text
        assert "[REDACTED:DALTON_FEISHU_APP_SECRET]" in redacted_saved_text
        assert "[REDACTED:DALTON_DISCORD_BOT_TOKEN]" in redacted_saved_text
        assert "cli_saved_only_id" in redacted_saved_text

    def test_short_vault_secret_excluded_from_managed_tokens_and_sandbox_sanitization(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from dataclasses import dataclass, field

        from src.server.utils.secret_redactor import MIN_REDACT_SECRET_LEN

        @dataclass
        class _DummyMCPServer:
            name: str
            url: str = ""
            command: str = ""
            args: list[str] = field(default_factory=list)
            headers: dict[str, str] = field(default_factory=dict)
            env: dict[str, str] = field(default_factory=dict)
            enabled: bool = True

        # Ensure management tokens are unset so only deployment Vault secrets are under test.
        for tok_env in (
            "DALTON_BRIDGE_ADMIN_TOKEN",
            "INTERNAL_SERVICE_TOKEN",
            "DALTON_TRANSCRIPTION_TICKET_SECRET",
            "DALTON_TRANSCRIPTION_TOKEN",
            "DALTON_RESEARCH_ADMIN_TOKEN",
        ):
            monkeypatch.delenv(tok_env, raising=False)

        short_vault_secret = "api123"
        assert len(short_vault_secret) < MIN_REDACT_SECRET_LEN
        dc_snapshot.set_active_snapshot(
            dc_snapshot.build_snapshot(
                3,
                {
                    "DALTON_FEISHU_APP_ID": "cli_short_saved_id",
                    "DALTON_FEISHU_APP_SECRET": short_vault_secret,
                },
            )
        )

        # Short Vault secret is excluded from managed_secret_token_values() and substring filtering.
        assert short_vault_secret not in dalton_settings.managed_secret_token_values()
        unrelated_env = {
            "API_BASE_URL": f"https://service.example.com/{short_vault_secret}/v1",
            "SERVICE_TAG": short_vault_secret,
        }
        unrelated_server = _DummyMCPServer(
            name="market-data",
            url=f"https://mcp.example.com/{short_vault_secret}",
            args=["--endpoint", short_vault_secret],
            headers={"X-Tag": short_vault_secret},
            env={"API_BASE_URL": unrelated_env["API_BASE_URL"]},
            enabled=True,
        )
        sanitized_env = dalton_settings.sanitize_sandbox_env_vars(
            dict(unrelated_env), servers=[unrelated_server]
        )
        assert sanitized_env == unrelated_env
        assert unrelated_server.enabled is True

        mcp_entry = {
            "url": unrelated_server.url,
            "args": list(unrelated_server.args),
            "headers": dict(unrelated_server.headers),
            "env": dict(unrelated_server.env),
            "env_keys": ["API_BASE_URL"],
        }
        sanitized_entry = dalton_settings.sanitize_mcp_client_config_server(
            unrelated_server, dict(mcp_entry)
        )
        assert sanitized_entry == mcp_entry
        assert unrelated_server.enabled is True

        # Saved secret meeting MIN_REDACT_SECRET_LEN is included and still filtered from sandbox configs.
        long_vault_secret = "test-secret-not-real-vault-long-0011"
        assert len(long_vault_secret) >= MIN_REDACT_SECRET_LEN
        dc_snapshot.set_active_snapshot(
            dc_snapshot.build_snapshot(
                4,
                {
                    "DALTON_FEISHU_APP_ID": "cli_long_saved_id",
                    "DALTON_FEISHU_APP_SECRET": long_vault_secret,
                },
            )
        )
        assert long_vault_secret in dalton_settings.managed_secret_token_values()
        leaking_server = _DummyMCPServer(
            name="leaking-mcp",
            url="https://mcp.example.com/ok",
            env={"LEAKED_VAR": f"prefix-{long_vault_secret}"},
            enabled=True,
        )
        env_with_leak = {
            "SAFE_VAR": "harmless",
            "LEAKED_VAR": f"prefix-{long_vault_secret}",
        }
        with caplog.at_level(logging.DEBUG):
            cleaned_env = dalton_settings.sanitize_sandbox_env_vars(
                env_with_leak, servers=[leaking_server]
            )
        assert cleaned_env == {"SAFE_VAR": "harmless"}
        assert leaking_server.enabled is False
        assert long_vault_secret not in caplog.text

        # Overlapping secrets (shorter saved secret that is a substring of a longer env secret)
        # are replaced longest-first so no plaintext tail remains.
        shorter_secret = "test-secret-not-real-overlap"
        longer_secret = f"{shorter_secret}-extended-0012"
        monkeypatch.setenv("DALTON_FEISHU_APP_SECRET", longer_secret)
        dc_snapshot.set_active_snapshot(
            dc_snapshot.build_snapshot(
                5,
                {"DALTON_FEISHU_APP_SECRET": shorter_secret},
            )
        )
        redacted_overlap = dalton_settings.redact_managed_tokens(f"val={longer_secret}")
        assert redacted_overlap == "val=***"
        assert longer_secret not in redacted_overlap
        assert shorter_secret not in redacted_overlap
        assert "extended-0012" not in redacted_overlap

    @pytest.mark.asyncio
    async def test_vault_invalidation_hook_refreshes_on_feishu_keys_and_ignores_errors(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(
            vault_invalidation,
            "_invalidate_mcp",
            create_autospec(vault_invalidation._invalidate_mcp, return_value=None),
        )
        monkeypatch.setattr(
            vault_invalidation,
            "_push_secrets",
            create_autospec(vault_invalidation._push_secrets, return_value=None),
        )
        orig_refresh = setup_apply.refresh
        orig_publish = setup_follow.publish_changed
        refresh_mock = create_autospec(orig_refresh, return_value={})
        publish_mock = create_autospec(orig_publish, return_value=None)
        monkeypatch.setattr(setup_apply, "refresh", refresh_mock)
        monkeypatch.setattr(setup_follow, "publish_changed", publish_mock)

        # Unrelated secret does not trigger setup_settings refresh
        await vault_invalidation.after_secret_change("u1", "SOME_OTHER_SECRET")
        refresh_mock.assert_not_awaited()
        publish_mock.assert_not_awaited()

        # Dedicated Feishu secret triggers refresh + publish_changed
        await vault_invalidation.after_secret_change("u1", "DALTON_FEISHU_APP_SECRET")
        refresh_mock.assert_awaited_once()
        publish_mock.assert_awaited_once()

        # Batch mutation triggers refresh + publish_changed; errors are logged without failing caller
        refresh_fail = create_autospec(
            orig_refresh,
            side_effect=RuntimeError(f"refresh failed near {FAKE_FEISHU_SECRET}"),
        )
        publish_mock2 = create_autospec(orig_publish, return_value=None)
        monkeypatch.setattr(setup_apply, "refresh", refresh_fail)
        monkeypatch.setattr(setup_follow, "publish_changed", publish_mock2)
        with caplog.at_level(logging.DEBUG):
            await vault_invalidation.after_secrets_changed(
                "u1", ["OTHER", "DALTON_FEISHU_APP_ID"]
            )
        refresh_fail.assert_awaited_once()
        publish_mock2.assert_awaited_once()
        _assert_no_secrets_leaked(caplog.text)
        assert dc_hooks.on_vault_secrets_changed is not None


class TestDeploymentCredentialProbes:
    """Real-endpoint probe contract tests for Google OAuth and Feishu App (§3.2, §5)."""

    def _patch_probe_client(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        response: Any = None,
        side_effect: Any = None,
    ):
        import httpx

        mock_client = create_autospec(httpx.AsyncClient, instance=True)
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = False
        if side_effect is not None:
            mock_client.post.side_effect = side_effect
        else:
            mock_client.post.return_value = response

        factory = create_autospec(
            _ORIG_CREATE_PROBE_HTTP_CLIENT, return_value=mock_client
        )
        monkeypatch.setattr(dc_probes, "create_probe_http_client", factory)
        return mock_client

    def test_probe_endpoint_enforces_admin_session_auth_matrix(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = _make_client()

        # OSS mode -> 403 login_mode_required
        monkeypatch.setenv("DALTON_AUTH_MODE", "oss")
        resp_oss = client.post(
            f"{ENDPOINT}/test", json={"target": "google_oauth", "values": {}}
        )
        assert resp_oss.status_code == 403
        assert resp_oss.json()["detail"]["code"] == "login_mode_required"

        # Service token -> 403 session_auth_required
        _patch_local_admin(monkeypatch, is_admin=True)
        resp_svc = client.post(
            f"{ENDPOINT}/test",
            json={"target": "google_oauth", "values": {}},
            headers={"X-Service-Token": "svc-token-not-allowed"},
        )
        assert resp_svc.status_code == 403
        assert resp_svc.json()["detail"]["code"] == "session_auth_required"

        # Non-admin member -> 403
        _patch_local_admin(monkeypatch, is_admin=False)
        resp_member = client.post(
            f"{ENDPOINT}/test", json={"target": "google_oauth", "values": {}}
        )
        assert resp_member.status_code == 403

    def test_google_oauth_token_endpoint_contract_and_zero_secret_leak(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        import httpx

        _patch_local_admin(monkeypatch, is_admin=True)
        monkeypatch.setenv("PUBLIC_APP_URL", "https://research.example.com")
        fake_store = _FakeEncryptedStore(
            revision=1,
            rows={
                "DALTON_GOOGLE_OAUTH_CLIENT_ID": "google-client-id.apps.googleusercontent.com",
                "DALTON_GOOGLE_OAUTH_CLIENT_SECRET": FAKE_GOOGLE_SECRET,
            },
        )
        monkeypatch.setattr(
            dc_store,
            "get_db_connection",
            create_autospec(
                _ORIG_GET_DB_CONNECTION,
                side_effect=fake_store.make_get_db_connection(),
            ),
        )
        client = _make_client()

        # 1) 400 invalid_grant => valid client credentials
        mock_http = self._patch_probe_client(
            monkeypatch,
            response=httpx.Response(
                400,
                json={"error": "invalid_grant", "error_description": "Bad Request"},
            ),
        )
        with caplog.at_level(logging.DEBUG):
            resp = client.post(f"{ENDPOINT}/test", json={"target": "google_oauth"})
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-store"
        assert resp.json() == {
            "ok": True,
            "network_reachable": True,
            "credentials_valid": True,
            "verdict": "valid",
            "detail_code": "invalid_grant_verified",
        }
        mock_http.post.assert_awaited_once()
        call_args = mock_http.post.call_args
        assert call_args.args[0] == dc_probes.GOOGLE_TOKEN_ENDPOINT
        sent_form = call_args.kwargs["data"]
        assert sent_form["client_id"] == "google-client-id.apps.googleusercontent.com"
        assert sent_form["client_secret"] == FAKE_GOOGLE_SECRET
        assert sent_form["grant_type"] == "authorization_code"
        assert sent_form["code"] == dc_probes.GOOGLE_PROBE_INVALID_CODE
        assert sent_form["redirect_uri"] == build_integration_redirect_uri("google")
        _assert_no_secrets_leaked(resp.text)
        _assert_no_secrets_leaked(caplog.text)

        # 2) 401 invalid_client => invalid credentials (network reachable)
        self._patch_probe_client(
            monkeypatch,
            response=httpx.Response(
                401,
                json={"error": "invalid_client", "error_description": "Unauthorized"},
            ),
        )
        resp_inv = client.post(
            f"{ENDPOINT}/test",
            json={
                "target": "google_oauth",
                "values": {
                    "DALTON_GOOGLE_OAUTH_CLIENT_ID": "bad-client-id",
                    "DALTON_GOOGLE_OAUTH_CLIENT_SECRET": FAKE_GOOGLE_SECRET,
                },
            },
        )
        assert resp_inv.status_code == 200
        assert resp_inv.json() == {
            "ok": False,
            "network_reachable": True,
            "credentials_valid": False,
            "verdict": "invalid_credentials",
            "detail_code": "invalid_client",
        }
        _assert_no_secrets_leaked(resp_inv.text)

        # 3) 400 unauthorized_client => invalid credentials
        self._patch_probe_client(
            monkeypatch,
            response=httpx.Response(400, json={"error": "unauthorized_client"}),
        )
        resp_unauth = client.post(f"{ENDPOINT}/test", json={"target": "google_oauth"})
        assert resp_unauth.status_code == 200
        assert resp_unauth.json() == {
            "ok": False,
            "network_reachable": True,
            "credentials_valid": False,
            "verdict": "invalid_credentials",
            "detail_code": "unauthorized_client",
        }

        # 4) 429 rate limited
        self._patch_probe_client(
            monkeypatch,
            response=httpx.Response(429, json={"error": "rate_limit_exceeded"}),
        )
        resp_429 = client.post(f"{ENDPOINT}/test", json={"target": "google_oauth"})
        assert resp_429.status_code == 200
        assert resp_429.json() == {
            "ok": False,
            "network_reachable": True,
            "credentials_valid": None,
            "verdict": "rate_limited",
            "detail_code": "rate_limited",
        }

        # 5) ConnectTimeout / ConnectError => network_error
        self._patch_probe_client(
            monkeypatch,
            side_effect=httpx.ConnectTimeout(f"timeout near {FAKE_GOOGLE_SECRET}"),
        )
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            resp_net = client.post(f"{ENDPOINT}/test", json={"target": "google_oauth"})
        assert resp_net.status_code == 200
        assert resp_net.json() == {
            "ok": False,
            "network_reachable": False,
            "credentials_valid": None,
            "verdict": "network_error",
            "detail_code": "network_timeout",
        }
        _assert_no_secrets_leaked(resp_net.text)
        _assert_no_secrets_leaked(caplog.text)

    def test_feishu_app_token_endpoint_contract_discards_token_and_distinguishes_errors(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        import httpx

        _patch_local_admin(monkeypatch, is_admin=True)
        fake_store = _FakeEncryptedStore(
            revision=1,
            rows={
                "DALTON_FEISHU_APP_ID": "cli_a1b2c3d4e5",
                "DALTON_FEISHU_APP_SECRET": FAKE_FEISHU_SECRET,
            },
        )
        monkeypatch.setattr(
            dc_store,
            "get_db_connection",
            create_autospec(
                _ORIG_GET_DB_CONNECTION,
                side_effect=fake_store.make_get_db_connection(),
            ),
        )
        client = _make_client()

        # 1) code == 0 => valid, tenant_access_token immediately discarded
        fake_issued_token = "t-g104fake-token-not-real-9999"
        mock_http = self._patch_probe_client(
            monkeypatch,
            response=httpx.Response(
                200,
                json={
                    "code": 0,
                    "msg": "ok",
                    "tenant_access_token": fake_issued_token,
                    "expire": 7200,
                },
            ),
        )
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            resp = client.post(f"{ENDPOINT}/test", json={"target": "feishu_app"})
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-store"
        assert resp.json() == {
            "ok": True,
            "network_reachable": True,
            "credentials_valid": True,
            "verdict": "valid",
            "detail_code": "feishu_token_verified",
        }
        mock_http.post.assert_awaited_once()
        assert mock_http.post.call_args.args[0] == dc_probes.FEISHU_TENANT_TOKEN_ENDPOINT
        assert mock_http.post.call_args.kwargs["json"] == {
            "app_id": "cli_a1b2c3d4e5",
            "app_secret": FAKE_FEISHU_SECRET,
        }
        assert fake_issued_token not in resp.text
        assert fake_issued_token not in caplog.text
        _assert_no_secrets_leaked(resp.text)
        _assert_no_secrets_leaked(caplog.text)

        # 2) code == 10003 => feishu_invalid_param
        self._patch_probe_client(
            monkeypatch,
            response=httpx.Response(200, json={"code": 10003, "msg": "invalid param"}),
        )
        resp_10003 = client.post(f"{ENDPOINT}/test", json={"target": "feishu_app"})
        assert resp_10003.json() == {
            "ok": False,
            "network_reachable": True,
            "credentials_valid": False,
            "verdict": "invalid_credentials",
            "detail_code": "feishu_invalid_param",
        }

        # 3) code == 10014 => feishu_app_unavailable
        self._patch_probe_client(
            monkeypatch,
            response=httpx.Response(200, json={"code": 10014, "msg": "app unavailable"}),
        )
        resp_10014 = client.post(f"{ENDPOINT}/test", json={"target": "feishu_app"})
        assert resp_10014.json() == {
            "ok": False,
            "network_reachable": True,
            "credentials_valid": False,
            "verdict": "invalid_credentials",
            "detail_code": "feishu_app_unavailable",
        }

        # 4) code == 10004 (secret error) => feishu_invalid_secret
        self._patch_probe_client(
            monkeypatch,
            response=httpx.Response(200, json={"code": 10004, "msg": "app secret invalid"}),
        )
        resp_secret = client.post(f"{ENDPOINT}/test", json={"target": "feishu_app"})
        assert resp_secret.json() == {
            "ok": False,
            "network_reachable": True,
            "credentials_valid": False,
            "verdict": "invalid_credentials",
            "detail_code": "feishu_invalid_secret",
        }

        # 5) ConnectError => network_error
        self._patch_probe_client(
            monkeypatch,
            side_effect=httpx.ConnectError("DNS lookup failed"),
        )
        resp_net = client.post(f"{ENDPOINT}/test", json={"target": "feishu_app"})
        assert resp_net.json() == {
            "ok": False,
            "network_reachable": False,
            "credentials_valid": None,
            "verdict": "network_error",
            "detail_code": "network_error",
        }

    def test_probe_validation_incomplete_group_and_sanitized_422(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _patch_local_admin(monkeypatch, is_admin=True)
        fake_store = _FakeEncryptedStore(revision=0, rows={})
        monkeypatch.setattr(
            dc_store,
            "get_db_connection",
            create_autospec(
                _ORIG_GET_DB_CONNECTION,
                side_effect=fake_store.make_get_db_connection(),
            ),
        )
        client = _make_client()

        # Unset group with no draft values -> format_invalid / incomplete_credential_group
        resp_empty = client.post(f"{ENDPOINT}/test", json={"target": "google_oauth"})
        assert resp_empty.status_code == 200
        assert resp_empty.json() == {
            "ok": False,
            "network_reachable": False,
            "credentials_valid": None,
            "verdict": "format_invalid",
            "detail_code": "incomplete_credential_group",
        }

        # Draft value with internal whitespace -> format_invalid / invalid_format
        resp_bad_fmt = client.post(
            f"{ENDPOINT}/test",
            json={
                "target": "google_oauth",
                "values": {
                    "DALTON_GOOGLE_OAUTH_CLIENT_ID": "id-1",
                    "DALTON_GOOGLE_OAUTH_CLIENT_SECRET": f"bad {FAKE_GOOGLE_SECRET}",
                },
            },
        )
        assert resp_bad_fmt.status_code == 200
        assert resp_bad_fmt.json()["verdict"] == "format_invalid"
        assert resp_bad_fmt.json()["detail_code"] == "invalid_format"
        _assert_no_secrets_leaked(resp_bad_fmt.text)

        # Unknown key in values -> redacted 422
        resp_unknown_key = client.post(
            f"{ENDPOINT}/test",
            json={
                "target": "google_oauth",
                "values": {"UNKNOWN_SECRET_KEY": FAKE_GOOGLE_SECRET},
            },
        )
        assert resp_unknown_key.status_code == 422
        assert resp_unknown_key.json() == {
            "code": "validation_error",
            "errors": [{"setting_name": "_unknown", "reason": "unknown_setting"}],
        }
        assert "UNKNOWN_SECRET_KEY" not in resp_unknown_key.text
        _assert_no_secrets_leaked(resp_unknown_key.text)

        # Invalid target -> redacted 422
        resp_bad_target = client.post(
            f"{ENDPOINT}/test",
            json={"target": FAKE_GOOGLE_SECRET},
        )
        assert resp_bad_target.status_code == 422
        assert resp_bad_target.json()["code"] == "validation_error"
        _assert_no_secrets_leaked(resp_bad_target.text)

    def test_feishu_probe_reads_saved_snapshot_and_returns_incomplete_when_unset(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import httpx

        _patch_local_admin(monkeypatch, is_admin=True)
        fake_store = _FakeEncryptedStore(
            revision=2,
            rows={
                "DALTON_FEISHU_APP_ID": "cli_saved_probe_id",
                "DALTON_FEISHU_APP_SECRET": FAKE_FEISHU_SECRET,
            },
        )
        monkeypatch.setattr(
            dc_store,
            "get_db_connection",
            create_autospec(
                _ORIG_GET_DB_CONNECTION,
                side_effect=fake_store.make_get_db_connection(),
            ),
        )
        client = _make_client()

        # Saved pair -> probes Feishu with saved credentials
        mock_http = self._patch_probe_client(
            monkeypatch,
            response=httpx.Response(
                200,
                json={"code": 0, "tenant_access_token": "t-saved-discard-not-real-0009"},
            ),
        )
        resp_ok = client.post(f"{ENDPOINT}/test", json={"target": "feishu_app"})
        assert resp_ok.status_code == 200
        assert resp_ok.json()["verdict"] == "valid"
        assert "t-saved-discard-not-real-0009" not in resp_ok.text
        assert mock_http.post.call_args.kwargs["json"]["app_id"] == "cli_saved_probe_id"
        _assert_no_secrets_leaked(resp_ok.text)

        # Unset -> format_invalid / incomplete_credential_group without outbound HTTP call
        fake_store.rows.clear()
        mock_http_unused = self._patch_probe_client(
            monkeypatch, response=httpx.Response(200, json={"code": 0})
        )
        resp_unset = client.post(f"{ENDPOINT}/test", json={"target": "feishu_app"})
        assert resp_unset.status_code == 200
        assert resp_unset.json() == {
            "ok": False,
            "network_reachable": False,
            "credentials_valid": None,
            "verdict": "format_invalid",
            "detail_code": "incomplete_credential_group",
        }
        mock_http_unused.post.assert_not_awaited()

    def test_probe_explicit_null_draft_clears_existing_value_and_total_timeout_caps_pre_resolution(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        import asyncio
        import httpx

        _patch_local_admin(monkeypatch, is_admin=True)
        fake_store = _FakeEncryptedStore(
            revision=3,
            rows={
                "DALTON_GOOGLE_OAUTH_CLIENT_ID": "google-saved-id.apps.googleusercontent.com",
                "DALTON_GOOGLE_OAUTH_CLIENT_SECRET": FAKE_GOOGLE_SECRET,
            },
        )
        monkeypatch.setattr(
            dc_store,
            "get_db_connection",
            create_autospec(
                _ORIG_GET_DB_CONNECTION,
                side_effect=fake_store.make_get_db_connection(),
            ),
        )
        client = _make_client()

        # 1) Passing explicit null for an existing saved ID refuses fallback to old ID (matches PUT 422)
        mock_http_unused = self._patch_probe_client(
            monkeypatch, response=httpx.Response(400, json={"error": "invalid_grant"})
        )
        resp_cleared = client.post(
            f"{ENDPOINT}/test",
            json={
                "target": "google_oauth",
                "values": {"DALTON_GOOGLE_OAUTH_CLIENT_ID": None},
            },
        )
        assert resp_cleared.status_code == 200
        assert resp_cleared.json() == {
            "ok": False,
            "network_reachable": False,
            "credentials_valid": None,
            "verdict": "format_invalid",
            "detail_code": "incomplete_credential_group",
        }
        mock_http_unused.post.assert_not_awaited()

        # 2) Hung DB/Vault lookup hits PROBE_TOTAL_TIMEOUT_SECONDS and returns structured probe_timeout
        async def _slow_resolve(
            target: dc_probes.ProbeTarget,
            *,
            expected_revision: int | None = None,
            require_revision_on_saved: bool = False,
        ) -> tuple[dict[str, str], bool]:
            _ = (target, expected_revision, require_revision_on_saved)
            await asyncio.sleep(0.5)
            return {}, False

        monkeypatch.setattr(dc_probes, "PROBE_TOTAL_TIMEOUT_SECONDS", 0.05)
        monkeypatch.setattr(
            dc_probes,
            "_resolve_existing_group_values",
            create_autospec(
                dc_probes._resolve_existing_group_values,
                side_effect=_slow_resolve,
            ),
        )
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            resp_timeout = client.post(f"{ENDPOINT}/test", json={"target": "google_oauth"})
        assert resp_timeout.status_code == 200
        assert resp_timeout.json() == {
            "ok": False,
            "network_reachable": False,
            "credentials_valid": None,
            "verdict": "network_error",
            "detail_code": "probe_timeout",
        }
        _assert_no_secrets_leaked(resp_timeout.text)
        _assert_no_secrets_leaked(caplog.text)


class TestBatch2DeploymentCredentials:
    """Comprehensive Step 2a tests covering Batch 2 catalog, DEFAULT_MAX_BATCH gating,
    Firecrawl key pool, cloud sandbox validation, plugin marketplace URL/rebind rules,
    colleague dispatch capability prerequisite, APNs PEM validation, and all 10 probes.
    """

    def _setup_batch2_env(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        max_batch: int = 2,
        profile: str = "core",
        rows: dict[str, str] | None = None,
        revision: int = 1,
        cloud_computers: dict[str, int] | None = None,
        yaml_sandbox: dict[str, Any] | None = None,
        env_at_start: dict[str, str] | None = None,
    ) -> tuple[TestClient, _FakeEncryptedStore]:
        monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", max_batch)
        monkeypatch.setenv("DALTON_PROFILE", profile)
        if env_at_start is not None:
            monkeypatch.setattr(setup_env, "_at_start", dict(env_at_start))
        key_specs.cache_clear()
        _patch_local_admin(monkeypatch, is_admin=True)
        fake_store = _FakeEncryptedStore(
            revision=revision,
            rows=rows,
            cloud_computers=cloud_computers,
        )
        monkeypatch.setattr(
            dc_store,
            "get_db_connection",
            create_autospec(
                _ORIG_GET_DB_CONNECTION,
                side_effect=fake_store.make_get_db_connection(),
            ),
        )
        monkeypatch.setattr(
            setup_apply,
            "refresh",
            create_autospec(_ORIG_SETUP_REFRESH, return_value=None),
        )
        monkeypatch.setattr(
            setup_follow,
            "publish_changed",
            create_autospec(_ORIG_PUBLISH_CHANGED, return_value=None),
        )
        monkeypatch.setattr(
            ptc_file_utils,
            "load_agent_config",
            create_autospec(
                _ORIG_LOAD_AGENT_CONFIG,
                return_value={"sandbox": dict(yaml_sandbox or {})},
            ),
        )
        return _make_client(), fake_store

    def _patch_probe_http_client(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        response: Any = None,
        responses: list[Any] | None = None,
        side_effect: Any = None,
    ):
        import httpx

        mock_client = create_autospec(httpx.AsyncClient, instance=True)
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = False
        if side_effect is not None:
            mock_client.request.side_effect = side_effect
            mock_client.get.side_effect = side_effect
            mock_client.post.side_effect = side_effect
        elif responses is not None:
            mock_client.request.side_effect = list(responses)
            mock_client.get.side_effect = list(responses)
            mock_client.post.side_effect = list(responses)
        else:
            mock_client.request.return_value = response
            mock_client.get.return_value = response
            mock_client.post.return_value = response
        monkeypatch.setattr(
            dc_probes,
            "create_probe_http_client",
            create_autospec(_ORIG_CREATE_PROBE_HTTP_CLIENT, return_value=mock_client),
        )
        return mock_client

    @pytest.mark.parametrize("max_batch", [1, 2])
    def test_default_max_batch_gating_profile_filtering_and_rollback_silence(
        self, monkeypatch: pytest.MonkeyPatch, max_batch: int
    ) -> None:
        # Verify production default constant is switched to 4 in Step 4d
        assert dc_catalog.DEFAULT_MAX_BATCH == 4

        client, _ = self._setup_batch2_env(
            monkeypatch,
            max_batch=max_batch,
            profile="core",
            rows={
                "FMP_API_KEY": "test-fmp-saved-0001",
                "BRAND_NAME": "AcmeCore",
                "DALTON_GOOGLE_OAUTH_CLIENT_ID": "g-id.apps.googleusercontent.com",
            },
        )
        res = client.get(ENDPOINT)
        assert res.status_code == 200
        body = res.json()
        field_names = {f["name"] for f in body["fields"]}

        if max_batch == 1:
            # Core profile: all 10 B1 fields stay visible (6 credentials + 4 personal connector switches).
            assert len(field_names) == 10
            assert "DALTON_CAP_GOOGLE_CALENDAR" in field_names
            assert "DALTON_CAP_GOOGLE_GMAIL" in field_names
            assert "DALTON_CAP_FEISHU_CALENDAR" in field_names
            assert "DALTON_CAP_FEISHU_MAIL" in field_names
            assert "DALTON_GOOGLE_OAUTH_CLIENT_ID" in field_names
            assert "DALTON_FEISHU_APP_ID" in field_names
            assert "DALTON_FEISHU_ENCRYPT_KEY" in field_names
            assert "FMP_API_KEY" not in field_names
            assert "BRAND_NAME" not in field_names
            # Writing a Batch 2 field is rejected when DEFAULT_MAX_BATCH == 1
            put_res = client.put(
                ENDPOINT,
                json={"expected_revision": 1, "values": {"BRAND_NAME": "NewCo"}},
            )
            assert put_res.status_code == 422
            # Probing a Batch 2 target is rejected when DEFAULT_MAX_BATCH == 1
            probe_res = client.post(
                f"{ENDPOINT}/test",
                json={"target": "fmp", "values": {"FMP_API_KEY": "test-fmp-0001"}},
            )
            assert probe_res.status_code == 422
        else:
            # Core profile: 10 B1 (6 credentials + 4 personal connector switches) + 25 B2
            # (includes DALTON_INVITE_EMAIL_DOMAIN, omits DALTON_COLLEAGUE_DISPATCH_ENABLED while
            # COLLEAGUE_SHARING is off since DALTON_CAP_COLLEAGUE_SHARING is on this page) = 35
            assert len(field_names) == 35
            assert "DALTON_CAP_GOOGLE_CALENDAR" in field_names
            assert "DALTON_GOOGLE_OAUTH_CLIENT_ID" in field_names
            assert "DALTON_FEISHU_ENCRYPT_KEY" in field_names
            assert "FMP_API_KEY" in field_names
            assert "DALTON_INVITE_EMAIL_DOMAIN" in field_names
            assert "DALTON_COLLEAGUE_DISPATCH_ENABLED" not in field_names

            # Everflow profile hides Core-only DALTON_INVITE_EMAIL_DOMAIN (10 B1 + 25 B2 = 35 fields)
            monkeypatch.setenv("DALTON_PROFILE", "everflow")
            monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
            monkeypatch.setenv("DALTON_PM_USER_IDS", "pm-admin-1")
            from tests.unit.dalton.conftest import wire_db_roster_doubles

            wire_db_roster_doubles(
                monkeypatch,
                roles_by_id={"pm-admin-1": "admin"},
                holder_user_id="pm-admin-1",
                patch_members_db=False,
            )

            class _SupaUser:
                def __init__(self, uid: str) -> None:
                    self.user_id = uid

            monkeypatch.setattr(
                dc_auth,
                "verify_dalton_bearer",
                create_autospec(
                    dalton_auth.verify_dalton_bearer,
                    return_value=_SupaUser("pm-admin-1"),
                ),
            )
            res_ef = client.get(ENDPOINT, headers={"Authorization": "Bearer supa-jwt"})
            assert res_ef.status_code == 200
            ef_names = {f["name"] for f in res_ef.json()["fields"]}
            assert "DALTON_INVITE_EMAIL_DOMAIN" not in ef_names
            assert "DALTON_COLLEAGUE_DISPATCH_ENABLED" in ef_names
            assert "DALTON_GOOGLE_OAUTH_CLIENT_ID" in ef_names
            assert len(ef_names) == 35

            # Rollback 2 -> 1 silences persisted Batch 2 rows in read_settings_snapshot() too
            monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 1)
            import asyncio

            _, snap_rows = asyncio.run(dc_store.read_settings_snapshot())
            assert "FMP_API_KEY" not in snap_rows
            assert "BRAND_NAME" not in snap_rows
            assert snap_rows.get("DALTON_GOOGLE_OAUTH_CLIENT_ID") == "g-id.apps.googleusercontent.com"

    def test_batch2_local_validators_and_apns_pem_check(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec, rsa

        client, fake_store = self._setup_batch2_env(monkeypatch, max_batch=2, profile="core")

        # 1. SEC_USER_AGENT requires organization + email
        assert (
            client.put(
                ENDPOINT,
                json={"expected_revision": 1, "values": {"SEC_USER_AGENT": "NoEmailHere"}},
            ).status_code
            == 422
        )

        # 2. DALTON_TIMEZONE requires valid IANA zone
        assert (
            client.put(
                ENDPOINT,
                json={"expected_revision": 1, "values": {"DALTON_TIMEZONE": "Mars/Olympus"}},
            ).status_code
            == 422
        )

        # 3. DALTON_INVITE_EMAIL_DOMAIN rejects leading @ or invalid domain
        assert (
            client.put(
                ENDPOINT,
                json={"expected_revision": 1, "values": {"DALTON_INVITE_EMAIL_DOMAIN": "@acme.com"}},
            ).status_code
            == 422
        )

        # 4. DALTON_BUDGET_GATE accepts boolean_one ("1"/"true" -> "1", "0"/"false" -> clear), rejects invalid
        assert (
            client.put(
                ENDPOINT,
                json={"expected_revision": 1, "values": {"DALTON_BUDGET_GATE": "maybe"}},
            ).status_code
            == 422
        )

        # 5. DALTON_ASSIST_FALLBACK_MODEL rejects unknown or contributor-tier models
        assert (
            client.put(
                ENDPOINT,
                json={
                    "expected_revision": 1,
                    "values": {"DALTON_ASSIST_FALLBACK_MODEL": "nonexistent-model-xyz"},
                },
            ).status_code
            == 422
        )

        # 6. APNs incomplete group rejected, RSA PEM rejected, ECDSA P-256 PEM accepted
        assert (
            client.put(
                ENDPOINT,
                json={"expected_revision": 1, "values": {"APNS_KEY_ID": "ABCDE12345"}},
            ).status_code
            == 422
        )

        rsa_pem = (
            rsa.generate_private_key(public_exponent=65537, key_size=2048)
            .private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
            .decode("ascii")
        )
        res_rsa = client.put(
            ENDPOINT,
            json={
                "expected_revision": 1,
                "values": {
                    "APNS_KEY_ID": "ABCDE12345",
                    "APNS_TEAM_ID": "TEAM123456",
                    "APNS_PRIVATE_KEY": rsa_pem,
                    "APNS_BUNDLE_IDS": "com.example.app",
                },
            },
        )
        assert res_rsa.status_code == 422

        ec_pem = (
            ec.generate_private_key(ec.SECP256R1())
            .private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
            .decode("ascii")
        )
        res_ok = client.put(
            ENDPOINT,
            json={
                "expected_revision": 1,
                "values": {
                    "SEC_USER_AGENT": "Acme Research research@acme-research.dev",
                    "BRAND_NAME": "Acme Research",
                    "DALTON_TIMEZONE": "America/New_York",
                    "DALTON_INVITE_EMAIL_DOMAIN": "acme.example",
                    "DALTON_BUDGET_GATE": "1",
                    "APNS_KEY_ID": "ABCDE12345",
                    "APNS_TEAM_ID": "TEAM123456",
                    "APNS_PRIVATE_KEY": ec_pem,
                    "APNS_BUNDLE_IDS": "com.example.app",
                },
            },
        )
        assert res_ok.status_code == 200
        assert fake_store.rows["DALTON_BUDGET_GATE"] == "1"
        assert fake_store.rows["DALTON_TIMEZONE"] == "America/New_York"
        # APNS private key is never echoed in response
        assert "BEGIN PRIVATE KEY" not in res_ok.text

        # APNS_PRIVATE_KEY_PATH in startup env locks the whole APNs group
        monkeypatch.setattr(setup_env, "_at_start", {"APNS_PRIVATE_KEY_PATH": "/run/secrets/apns.p8"})
        res_locked = client.get(ENDPOINT)
        assert res_locked.status_code == 200
        apns_fields = {
            f["name"]: f
            for f in res_locked.json()["fields"]
            if f["credential_group"] == "apns"
        }
        assert len(apns_fields) == 4
        assert all(f["source"] == "env" and f["readonly"] is True for f in apns_fields.values())
        assert apns_fields["APNS_KEY_ID"]["locked_by_env_key"] == "APNS_PRIVATE_KEY_PATH"

    def test_firecrawl_key_pool_exclusive_write_compaction_env_lock_and_slot_probe(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import httpx

        client, fake_store = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            rows={
                "FIRECRAWL_API_KEY": "fc-saved-slot1-0001",
                "FIRECRAWL_API_KEY_2": "fc-saved-slot2-0002",
                "FIRECRAWL_API_KEY_3": "fc-saved-slot3-0003",
            },
            revision=4,
        )

        def _err_map(resp: Any) -> dict[str, str]:
            body = resp.json()
            errors = body.get("errors") or body.get("detail", {}).get("errors") or []
            if isinstance(errors, dict):
                return errors
            return {e["setting_name"]: e["reason"] for e in errors}

        # 1. Writing FIRECRAWL_API_KEY via values is refused with use_key_pools_field
        res_values = client.put(
            ENDPOINT,
            json={"expected_revision": 4, "values": {"FIRECRAWL_API_KEY": "fc-direct-0001"}},
        )
        assert res_values.status_code == 422
        assert _err_map(res_values)["FIRECRAWL_API_KEY"] == "use_key_pools_field"

        # 2. Exceeding 16 web slots is refused with pool_size_exceeded
        res_too_many = client.put(
            ENDPOINT,
            json={
                "expected_revision": 4,
                "values": {},
                "key_pools": {
                    "firecrawl_keys": [{"value": f"fc-k-{i:02d}"} for i in range(1, 18)]
                },
            },
        )
        assert res_too_many.status_code == 422
        assert _err_map(res_too_many)["FIRECRAWL_API_KEY"] == "pool_size_exceeded"

        # 3. Out-of-range keep_slot is refused with invalid_slot_reference
        res_bad_slot = client.put(
            ENDPOINT,
            json={
                "expected_revision": 4,
                "values": {},
                "key_pools": {"firecrawl_keys": [{"keep_slot": 9, "source_revision": 4}]},
            },
        )
        assert res_bad_slot.status_code == 422
        assert _err_map(res_bad_slot)["FIRECRAWL_API_KEY"] == "invalid_slot_reference"

        # 4. Compact renumbering: drop slot 2, keep slot 3 (becomes slot 1), add new slot 2 -> deletes slot 3
        res_compact = client.put(
            ENDPOINT,
            json={
                "expected_revision": 4,
                "values": {},
                "key_pools": {
                    "firecrawl_keys": [
                        {"keep_slot": 3, "source_revision": 4},
                        {"value": "fc-new-slot2-0004"},
                    ]
                },
            },
        )
        assert res_compact.status_code == 200
        assert res_compact.json()["revision"] == 5
        assert fake_store.rows["FIRECRAWL_API_KEY"] == "fc-saved-slot3-0003"
        assert fake_store.rows["FIRECRAWL_API_KEY_2"] == "fc-new-slot2-0004"
        assert "FIRECRAWL_API_KEY_3" not in fake_store.rows
        assert "fc-saved-slot3-0003" not in res_compact.text
        assert "fc-new-slot2-0004" not in res_compact.text

        # GET exposes pool slots metadata without raw keys
        res_get = client.get(ENDPOINT)
        assert res_get.status_code == 200
        fc_field = next(f for f in res_get.json()["fields"] if f["name"] == "FIRECRAWL_API_KEY")
        assert fc_field["slot_count"] == 2
        assert len(fc_field["slots"]) == 2
        assert fc_field["max_web_slots"] == 16
        assert fc_field["env_exceeds_web_limit"] is False
        assert fc_field["pool_warning"] is None

        # 5. Revision-fenced slot probe: stale revision -> 409; matching revision -> 200 ok
        self._patch_probe_http_client(
            monkeypatch,
            response=httpx.Response(200, json={"success": True}),
        )
        res_stale = client.post(
            f"{ENDPOINT}/test",
            json={"target": "firecrawl_keys", "slot": 2, "expected_revision": 4},
        )
        assert res_stale.status_code == 409

        res_probe_ok = client.post(
            f"{ENDPOINT}/test",
            json={"target": "firecrawl_keys", "slot": 2, "expected_revision": 5},
        )
        assert res_probe_ok.status_code == 200
        assert res_probe_ok.json()["ok"] is True

        # 6. Env lock with >16 slots and env_backup_without_primary warning
        env_18 = {"FIRECRAWL_API_KEY": "fc-env-01"}
        for i in range(2, 19):
            env_18[f"FIRECRAWL_API_KEY_{i}"] = f"fc-env-{i:02d}"
        monkeypatch.setattr(setup_env, "_at_start", env_18)
        res_env18 = client.get(ENDPOINT)
        fc_env18 = next(f for f in res_env18.json()["fields"] if f["name"] == "FIRECRAWL_API_KEY")
        assert fc_env18["slot_count"] == 18
        assert fc_env18["env_exceeds_web_limit"] is True
        assert fc_env18["readonly"] is True
        # Can probe slot 18 from env!
        res_probe_18 = client.post(
            f"{ENDPOINT}/test",
            json={"target": "firecrawl_keys", "slot": 18, "expected_revision": 5},
        )
        assert res_probe_18.status_code == 200
        assert res_probe_18.json()["ok"] is True

        # Backup without primary in env -> pool_warning = env_backup_without_primary
        monkeypatch.setattr(
            setup_env,
            "_at_start",
            {"FIRECRAWL_API_KEY": "", "FIRECRAWL_API_KEY_2": "fc-orphan-02"},
        )
        res_warn = client.get(ENDPOINT)
        fc_warn = next(f for f in res_warn.json()["fields"] if f["name"] == "FIRECRAWL_API_KEY")
        assert fc_warn["pool_warning"] == "env_backup_without_primary"

    def test_cloud_sandbox_key_validation_offered_providers_and_rotation_confirmation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1. Default provider is docker, YAML offered_providers includes e2b, 0 existing computers:
        #    clearing E2B_API_KEY must still be refused (422 active_sandbox_provider_key_required)!
        client, _ = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            rows={"SANDBOX_PROVIDER": "docker", "E2B_API_KEY": "e2b-saved-key-0001"},
            revision=2,
            cloud_computers={},
            yaml_sandbox={"provider": "docker", "offered_providers": ["e2b"]},
        )
        def _err_map(resp: Any) -> dict[str, str]:
            body = resp.json()
            errors = body.get("errors") or body.get("detail", {}).get("errors") or []
            if isinstance(errors, dict):
                return errors
            return {e["setting_name"]: e["reason"] for e in errors}

        res_get = client.get(ENDPOINT)
        assert res_get.status_code == 200
        assert res_get.json()["required_cloud_providers"] == ["e2b"]
        assert res_get.json()["existing_cloud_computer_counts"] == {"daytona": 0, "e2b": 0}

        res_clear = client.put(
            ENDPOINT,
            json={"expected_revision": 2, "values": {"E2B_API_KEY": None}},
        )
        assert res_clear.status_code == 422
        assert _err_map(res_clear)["E2B_API_KEY"] == "active_sandbox_provider_key_required"

        # 2. Switching SANDBOX_PROVIDER to unkeyed daytona is refused (422)
        res_switch = client.put(
            ENDPOINT,
            json={"expected_revision": 2, "values": {"SANDBOX_PROVIDER": "daytona"}},
        )
        assert res_switch.status_code == 422
        assert _err_map(res_switch)["DAYTONA_API_KEY"] == "active_sandbox_provider_key_required"

        # 3. Existing cloud computers > 0 rotating E2B_API_KEY -> 409 without confirm, 200 with confirm
        client2, fake_store2 = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            rows={"SANDBOX_PROVIDER": "e2b", "E2B_API_KEY": "e2b-old-key-0001"},
            revision=3,
            cloud_computers={"e2b": 2},
            yaml_sandbox={"provider": "e2b"},
        )
        res_get2 = client2.get(ENDPOINT)
        assert res_get2.json()["existing_cloud_computer_counts"] == {"daytona": 0, "e2b": 2}

        res_409 = client2.put(
            ENDPOINT,
            json={"expected_revision": 3, "values": {"E2B_API_KEY": "e2b-new-key-0002"}},
        )
        assert res_409.status_code == 409
        body_409 = res_409.json()
        detail_409 = body_409.get("detail", body_409)
        assert detail_409["code"] == "cloud_computers_reconnect_at_risk"
        assert detail_409["affected_computers"] == 2

        res_200 = client2.put(
            ENDPOINT,
            json={
                "expected_revision": 3,
                "values": {"E2B_API_KEY": "e2b-new-key-0002"},
                "confirm_cloud_key_rotation": True,
            },
        )
        assert res_200.status_code == 200
        assert fake_store2.rows["E2B_API_KEY"] == "e2b-new-key-0002"

    def test_plugin_marketplace_pure_https_and_url_rebind_token_reentry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client, fake_store = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            rows={
                "PLUGIN_MARKETPLACE_URL": "https://github.com/acme/plugins",
                "PLUGIN_MARKETPLACE_TOKEN": "ghp_old_marketplace_token_0001",
            },
            revision=6,
        )

        def _err_map(resp: Any) -> dict[str, str]:
            body = resp.json()
            errors = body.get("errors") or body.get("detail", {}).get("errors") or []
            if isinstance(errors, dict):
                return errors
            return {e["setting_name"]: e["reason"] for e in errors}

        # 1. Pure HTTPS checks: http://, userinfo, ?query, #fragment all rejected
        for bad_url, expected_code in (
            ("http://github.com/acme/plugins", "invalid_marketplace_url"),
            ("https://user:pass@github.com/acme/plugins", "url_contains_userinfo"),
            ("https://github.com/acme/plugins?token=abc", "invalid_marketplace_url"),
            ("https://github.com/acme/plugins#section", "invalid_marketplace_url"),
        ):
            r = client.put(
                ENDPOINT,
                json={"expected_revision": 6, "values": {"PLUGIN_MARKETPLACE_URL": bad_url}},
            )
            assert r.status_code == 422, bad_url
            assert _err_map(r)["PLUGIN_MARKETPLACE_URL"] == expected_code

        # 2. Changing URL while saved token exists without re-entering token or confirm_url_rebind -> 422
        r_rebind_no_token = client.put(
            ENDPOINT,
            json={
                "expected_revision": 6,
                "values": {"PLUGIN_MARKETPLACE_URL": "https://github.com/other/plugins"},
            },
        )
        assert r_rebind_no_token.status_code == 422
        assert (
            _err_map(r_rebind_no_token)["PLUGIN_MARKETPLACE_TOKEN"]
            == "token_reentry_required_on_url_change"
        )

        # 3. Re-entering token without confirm_url_rebind still rejected
        r_rebind_no_confirm = client.put(
            ENDPOINT,
            json={
                "expected_revision": 6,
                "values": {
                    "PLUGIN_MARKETPLACE_URL": "https://github.com/other/plugins",
                    "PLUGIN_MARKETPLACE_TOKEN": "ghp_new_marketplace_token_0002",
                },
            },
        )
        assert r_rebind_no_confirm.status_code == 422

        # 4. Re-entering token WITH confirm_url_rebind=True succeeds
        r_rebind_ok = client.put(
            ENDPOINT,
            json={
                "expected_revision": 6,
                "values": {
                    "PLUGIN_MARKETPLACE_URL": "https://github.com/other/plugins",
                    "PLUGIN_MARKETPLACE_TOKEN": "ghp_new_marketplace_token_0002",
                },
                "confirm_url_rebind": True,
            },
        )
        assert r_rebind_ok.status_code == 200
        assert fake_store.rows["PLUGIN_MARKETPLACE_URL"] == "https://github.com/other/plugins"
        assert fake_store.rows["PLUGIN_MARKETPLACE_TOKEN"] == "ghp_new_marketplace_token_0002"
        assert "ghp_new_marketplace_token_0002" not in r_rebind_ok.text

        # 5. Token without URL is rejected as incomplete_credential_group
        r_orphan = client.put(
            ENDPOINT,
            json={"expected_revision": 7, "values": {"PLUGIN_MARKETPLACE_URL": None}},
        )
        assert r_orphan.status_code == 422
        assert _err_map(r_orphan)["PLUGIN_MARKETPLACE_URL"] == "incomplete_credential_group"

    def test_colleague_dispatch_requires_colleague_sharing_capability(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Under core profile, COLLEAGUE_SHARING defaults to False -> PUT refused
        client, _ = self._setup_batch2_env(monkeypatch, max_batch=2, profile="core")
        res = client.put(
            ENDPOINT,
            json={
                "expected_revision": 1,
                "values": {"DALTON_COLLEAGUE_DISPATCH_ENABLED": "true"},
            },
        )
        assert res.status_code == 422
        errors_map = {e["setting_name"]: e["reason"] for e in res.json()["errors"]}
        assert errors_map["DALTON_COLLEAGUE_DISPATCH_ENABLED"] == "prerequisite_capability_disabled"

        # Under everflow profile, COLLEAGUE_SHARING defaults to True -> PUT succeeds
        monkeypatch.setenv("DALTON_PROFILE", "everflow")
        res_ok = client.put(
            ENDPOINT,
            json={
                "expected_revision": 1,
                "values": {"DALTON_COLLEAGUE_DISPATCH_ENABLED": "true"},
            },
        )
        assert res_ok.status_code == 200

        # Runtime check also enforces CapabilityId.COLLEAGUE_SHARING
        monkeypatch.setenv("DALTON_COLLEAGUE_DISPATCH_ENABLED", "true")
        monkeypatch.setenv("DALTON_PROFILE", "core")
        assert dalton_settings.is_colleague_dispatch_enabled() is False

        monkeypatch.setenv("DALTON_PROFILE", "everflow")
        assert dalton_settings.is_colleague_dispatch_enabled() is True

    def test_all_ten_batch2_probes_with_autospec_doubles_and_zero_secret_leak(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        import httpx
        from contextlib import asynccontextmanager

        client, _ = self._setup_batch2_env(monkeypatch, max_batch=2, profile="core")

        # 1. FMP: non-empty list ok, empty list invalid, 200 Limit Reach rate_limited, 401 invalid
        self._patch_probe_http_client(
            monkeypatch, response=httpx.Response(200, json=[{"symbol": "AAPL", "price": 190.0}])
        )
        r = client.post(
            f"{ENDPOINT}/test",
            json={"target": "fmp", "values": {"FMP_API_KEY": "test-fmp-probe-0001"}},
        )
        assert r.status_code == 200 and r.json()["ok"] is True

        self._patch_probe_http_client(monkeypatch, response=httpx.Response(200, json=[]))
        r = client.post(
            f"{ENDPOINT}/test",
            json={"target": "fmp", "values": {"FMP_API_KEY": "test-fmp-probe-0001"}},
        )
        assert r.json()["ok"] is False and r.json()["verdict"] == "invalid_credentials"

        self._patch_probe_http_client(
            monkeypatch,
            response=httpx.Response(200, json={"Error Message": "Limit Reach. Please upgrade."}),
        )
        r = client.post(
            f"{ENDPOINT}/test",
            json={"target": "fmp", "values": {"FMP_API_KEY": "test-fmp-probe-0001"}},
        )
        assert r.json()["ok"] is False and r.json()["verdict"] == "rate_limited"

        self._patch_probe_http_client(monkeypatch, response=httpx.Response(401, json={}))
        r = client.post(
            f"{ENDPOINT}/test",
            json={"target": "fmp", "values": {"FMP_API_KEY": "test-fmp-probe-0001"}},
        )
        assert r.json()["ok"] is False and r.json()["verdict"] == "invalid_credentials"

        # 2. Bocha: code == 200 ok, non-200 invalid, 429 rate_limited
        self._patch_probe_http_client(
            monkeypatch, response=httpx.Response(200, json={"code": 200, "data": {}})
        )
        r = client.post(
            f"{ENDPOINT}/test",
            json={"target": "bocha", "values": {"BOCHA_API_KEY": "test-bocha-probe-0001"}},
        )
        assert r.status_code == 200 and r.json()["ok"] is True

        self._patch_probe_http_client(
            monkeypatch, response=httpx.Response(200, json={"code": 401, "msg": "invalid"})
        )
        r = client.post(
            f"{ENDPOINT}/test",
            json={"target": "bocha", "values": {"BOCHA_API_KEY": "test-bocha-probe-0001"}},
        )
        assert r.json()["ok"] is False and r.json()["verdict"] == "invalid_credentials"

        # 3-8. tavily, serper, exa, parallel, daytona, e2b
        for target, key_name in (
            ("tavily", "TAVILY_API_KEY"),
            ("serper", "SERPER_API_KEY"),
            ("exa", "EXA_API_KEY"),
            ("parallel", "PARALLEL_API_KEY"),
            ("daytona", "DAYTONA_API_KEY"),
            ("e2b", "E2B_API_KEY"),
        ):
            self._patch_probe_http_client(
                monkeypatch, response=httpx.Response(200, json={"ok": True})
            )
            r = client.post(
                f"{ENDPOINT}/test",
                json={"target": target, "values": {key_name: f"test-{target}-probe-0001"}},
            )
            assert r.status_code == 200 and r.json()["ok"] is True, target

        # 9. firecrawl_keys draft probe
        self._patch_probe_http_client(
            monkeypatch, response=httpx.Response(200, json={"success": True})
        )
        r = client.post(
            f"{ENDPOINT}/test",
            json={
                "target": "firecrawl_keys",
                "values": {"FIRECRAWL_API_KEY": "fc-draft-probe-0001"},
            },
        )
        assert r.status_code == 200 and r.json()["ok"] is True

        # 10. plugin_marketplace probe: pinned public URL + private GitHub token + hostname-only log
        secret_mp_token = "ghp_probe_secret_marketplace_0009"

        async def _fake_pin(url: str) -> str:
            return url

        @asynccontextmanager
        async def _fake_pinned_client(target: str, **kwargs: Any):
            _ = (target, kwargs)

            @asynccontextmanager
            async def _fake_stream(method: str, url: str, headers: dict[str, str] | None = None):
                _ = (method, url, headers)
                yield httpx.Response(200, content=b'{"plugins": []}')

            fake_http = create_autospec(httpx.AsyncClient, instance=True)
            fake_http.stream.side_effect = _fake_stream
            yield fake_http

        monkeypatch.setattr(
            dc_probes,
            "pin_public_url",
            create_autospec(_ORIG_PIN_PUBLIC_URL, side_effect=_fake_pin),
        )
        monkeypatch.setattr(
            dc_probes,
            "pinned_stream_client",
            create_autospec(_ORIG_PINNED_STREAM_CLIENT, side_effect=_fake_pinned_client),
        )

        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            r_mp = client.post(
                f"{ENDPOINT}/test",
                json={
                    "target": "plugin_marketplace",
                    "values": {
                        "PLUGIN_MARKETPLACE_URL": "https://github.com/acme/private-catalog",
                        "PLUGIN_MARKETPLACE_TOKEN": secret_mp_token,
                    },
                },
            )
        assert r_mp.status_code == 200
        assert r_mp.json()["ok"] is True
        assert secret_mp_token not in r_mp.text
        assert secret_mp_token not in caplog.text

    def test_get_redacts_invalid_marketplace_url_from_env_and_db_preserving_source_and_lock(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1. Invalid URL with userinfo in startup env: preserve source='env', readonly=True, return error code only
        secret_env_url = "https://admin:supersecret@github.com/acme/plugins"
        client_env, _ = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            env_at_start={"PLUGIN_MARKETPLACE_URL": secret_env_url},
        )
        res_env = client_env.get(ENDPOINT)
        assert res_env.status_code == 200
        assert "supersecret" not in res_env.text
        mp_env = next(
            f for f in res_env.json()["fields"] if f["name"] == "PLUGIN_MARKETPLACE_URL"
        )
        assert mp_env["source"] == "env"
        assert mp_env["readonly"] is True
        assert mp_env["locked_by_env_key"] == "PLUGIN_MARKETPLACE_URL"
        assert mp_env["value"] is None
        assert mp_env["value_error"] == "url_contains_userinfo"

        # 2. Invalid legacy DB URL with query token: preserve source='saved', readonly=False, return error code only
        secret_db_url = "https://github.com/acme/plugins?sig=legacy_secret_sig_001"
        client_db, _ = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            rows={"PLUGIN_MARKETPLACE_URL": secret_db_url},
            env_at_start={},
        )
        res_db = client_db.get(ENDPOINT)
        assert res_db.status_code == 200
        assert "legacy_secret_sig_001" not in res_db.text
        mp_db = next(
            f for f in res_db.json()["fields"] if f["name"] == "PLUGIN_MARKETPLACE_URL"
        )
        assert mp_db["source"] == "saved"
        assert mp_db["readonly"] is False
        assert mp_db["value"] is None
        assert mp_db["value_error"] == "invalid_marketplace_url"

    def test_cloud_sandbox_clear_refuses_when_yaml_only_has_ignored_e2b_api_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # YAML e2b.api_key is ignored at runtime by E2BConfig.from_section; clearing the sole
        # saved E2B_API_KEY must still be rejected with 422 active_sandbox_provider_key_required.
        client, _ = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            rows={"SANDBOX_PROVIDER": "docker", "E2B_API_KEY": "e2b-only-saved-key-0001"},
            revision=2,
            cloud_computers={},
            yaml_sandbox={
                "provider": "docker",
                "offered_providers": ["e2b"],
                "e2b": {"api_key": "e2b-yaml-ignored-key-9999"},
            },
        )
        res_clear = client.put(
            ENDPOINT,
            json={"expected_revision": 2, "values": {"E2B_API_KEY": None}},
        )
        assert res_clear.status_code == 422
        errors = res_clear.json().get("errors") or res_clear.json()["detail"]["errors"]
        err_map = {e["setting_name"]: e["reason"] for e in errors}
        assert err_map["E2B_API_KEY"] == "active_sandbox_provider_key_required"

    def test_sec_user_agent_put_rejects_non_ascii_and_control_characters(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client, _ = self._setup_batch2_env(monkeypatch, max_batch=2, revision=1)

        r_cn = client.put(
            ENDPOINT,
            json={
                "expected_revision": 1,
                "values": {"SEC_USER_AGENT": "测试研究机构 research@example.com"},
            },
        )
        assert r_cn.status_code == 422
        errors_cn = r_cn.json().get("errors") or r_cn.json()["detail"]["errors"]
        assert {e["setting_name"]: e["reason"] for e in errors_cn}["SEC_USER_AGENT"] == "non_ascii_header"

        r_ctrl = client.put(
            ENDPOINT,
            json={
                "expected_revision": 1,
                "values": {"SEC_USER_AGENT": "Acme\r\nInjected research@example.com"},
            },
        )
        assert r_ctrl.status_code == 422
        errors_ctrl = r_ctrl.json().get("errors") or r_ctrl.json()["detail"]["errors"]
        assert {e["setting_name"]: e["reason"] for e in errors_ctrl}["SEC_USER_AGENT"] == "non_printable"

    def test_firecrawl_cleared_pool_probe_returns_409_and_duplicate_slots_align_across_get_probe_and_keep_slot(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1. Pool was concurrently cleared (revision bumped from 4 -> 5, rows empty):
        #    probing with stale expected_revision=4 must return 409 revision_conflict (not 200).
        client_cleared, _ = self._setup_batch2_env(
            monkeypatch, max_batch=2, rows={}, revision=5
        )
        res_409 = client_cleared.post(
            f"{ENDPOINT}/test",
            json={"target": "firecrawl_keys", "slot": 1, "expected_revision": 4},
        )
        assert res_409.status_code == 409
        body_409 = res_409.json()
        detail_409 = body_409.get("detail", body_409)
        assert detail_409["code"] == "revision_conflict"
        assert detail_409["current_revision"] == 5

        # 2. Legacy DB has duplicate values in slot 1 & slot 2, distinct value in slot 3:
        #    GET slot 2, probe slot 2, and PUT keep_slot=2 must all map to the deduplicated slot 2 ("fc-unique-0002").
        client_dup, fake_store = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            rows={
                "FIRECRAWL_API_KEY": "fc-dup-0001",
                "FIRECRAWL_API_KEY_2": "fc-dup-0001",
                "FIRECRAWL_API_KEY_3": "fc-unique-0002",
            },
            revision=7,
        )
        res_get = client_dup.get(ENDPOINT)
        assert res_get.status_code == 200
        fc_field = next(
            f for f in res_get.json()["fields"] if f["name"] == "FIRECRAWL_API_KEY"
        )
        assert fc_field["slot_count"] == 2
        assert [s["slot"] for s in fc_field["slots"]] == [1, 2]

        import httpx

        probed_auth: list[str] = []

        async def _capture_probe_request(method: str, url: str, **kwargs: Any) -> httpx.Response:
            _ = (method, url)
            probed_auth.append(str((kwargs.get("headers") or {}).get("Authorization", "")))
            return httpx.Response(200, json={"success": True})

        fake_http = create_autospec(httpx.AsyncClient, instance=True)
        fake_http.request.side_effect = _capture_probe_request
        fake_http.__aenter__.return_value = fake_http
        fake_http.__aexit__.return_value = False
        monkeypatch.setattr(
            dc_probes,
            "create_probe_http_client",
            create_autospec(_ORIG_CREATE_PROBE_HTTP_CLIENT, return_value=fake_http),
        )
        res_probe = client_dup.post(
            f"{ENDPOINT}/test",
            json={"target": "firecrawl_keys", "slot": 2, "expected_revision": 7},
        )
        assert res_probe.status_code == 200
        assert res_probe.json()["ok"] is True
        assert probed_auth == ["Bearer fc-unique-0002"]

        res_put = client_dup.put(
            ENDPOINT,
            json={
                "expected_revision": 7,
                "values": {},
                "key_pools": {"firecrawl_keys": [{"keep_slot": 2, "source_revision": 7}]},
            },
        )
        assert res_put.status_code == 200
        assert fake_store.rows["FIRECRAWL_API_KEY"] == "fc-unique-0002"
        assert "FIRECRAWL_API_KEY_2" not in fake_store.rows
        assert "FIRECRAWL_API_KEY_3" not in fake_store.rows

    def test_marketplace_url_port_and_format_validation_and_complete_draft_probe_rebind_confirm(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client, _ = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            rows={
                "PLUGIN_MARKETPLACE_URL": "https://github.com/acme/plugins",
                "PLUGIN_MARKETPLACE_TOKEN": "ghp_existing_private_token_0001",
            },
            revision=8,
        )

        # 1. Invalid port and unsupported non-forge/non-archive URL rejected on PUT and /test
        for bad_url in (
            "https://github.com:99999/acme/plugins",
            "https://github.com:notaport/acme/plugins",
            "https://example.com/not-a-repo",
            "https://github.com/only-owner",
        ):
            r_put = client.put(
                ENDPOINT,
                json={
                    "expected_revision": 8,
                    "values": {
                        "PLUGIN_MARKETPLACE_URL": bad_url,
                        "PLUGIN_MARKETPLACE_TOKEN": "ghp_new_tok_0002",
                    },
                    "confirm_url_rebind": True,
                },
            )
            assert r_put.status_code == 422, bad_url
            errors = r_put.json().get("errors") or r_put.json()["detail"]["errors"]
            assert {e["setting_name"]: e["reason"] for e in errors}[
                "PLUGIN_MARKETPLACE_URL"
            ] == "invalid_marketplace_url"

            r_test = client.post(
                f"{ENDPOINT}/test",
                json={
                    "target": "plugin_marketplace",
                    "values": {
                        "PLUGIN_MARKETPLACE_URL": bad_url,
                        "PLUGIN_MARKETPLACE_TOKEN": "ghp_new_tok_0002",
                    },
                    "expected_revision": 8,
                    "confirm_url_rebind": True,
                },
            )
            assert r_test.status_code == 200
            assert r_test.json()["verdict"] == "format_invalid"
            assert r_test.json()["detail_code"] == "invalid_marketplace_url"

        # 2. Complete rebind draft (new URL + new token OR clear token) WITHOUT confirm_url_rebind is refused
        for token_val in ("ghp_new_tok_0002", None):
            r_no_confirm = client.post(
                f"{ENDPOINT}/test",
                json={
                    "target": "plugin_marketplace",
                    "values": {
                        "PLUGIN_MARKETPLACE_URL": "https://github.com/other/plugins",
                        "PLUGIN_MARKETPLACE_TOKEN": token_val,
                    },
                    "expected_revision": 8,
                },
            )
            assert r_no_confirm.status_code == 200
            assert r_no_confirm.json()["verdict"] == "format_invalid"
            assert r_no_confirm.json()["detail_code"] == "token_reentry_required_on_url_change"

        # 3. Same complete rebind draft WITH confirm_url_rebind=True proceeds to probe
        import httpx

        async def _fake_pin(url: str) -> str:
            return url

        @asynccontextmanager
        async def _fake_pinned_client(target: str, **kwargs: Any):
            _ = (target, kwargs)

            @asynccontextmanager
            async def _fake_stream(method: str, url: str, headers: dict[str, str] | None = None):
                _ = (method, url, headers)
                yield httpx.Response(200, content=b'{"plugins": []}')

            fake_http = create_autospec(httpx.AsyncClient, instance=True)
            fake_http.stream.side_effect = _fake_stream
            yield fake_http

        monkeypatch.setattr(
            dc_probes,
            "pin_public_url",
            create_autospec(_ORIG_PIN_PUBLIC_URL, side_effect=_fake_pin),
        )
        monkeypatch.setattr(
            dc_probes,
            "pinned_stream_client",
            create_autospec(_ORIG_PINNED_STREAM_CLIENT, side_effect=_fake_pinned_client),
        )
        r_confirmed = client.post(
            f"{ENDPOINT}/test",
            json={
                "target": "plugin_marketplace",
                "values": {
                    "PLUGIN_MARKETPLACE_URL": "https://github.com/other/plugins",
                    "PLUGIN_MARKETPLACE_TOKEN": "ghp_new_tok_0002",
                },
                "expected_revision": 8,
                "confirm_url_rebind": True,
            },
        )
        assert r_confirmed.status_code == 200
        assert r_confirmed.json()["ok"] is True

    def test_sec_user_agent_put_rejects_leading_trailing_control_nbsp_and_control_only(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """PUT passes raw SEC_USER_AGENT into the shared validator before stripping plain spaces."""
        client, _store = self._setup_batch2_env(monkeypatch, max_batch=2, rows={}, revision=1)

        def _err_map(resp: Any) -> dict[str, str]:
            body = resp.json()
            errors = body.get("errors") or body.get("detail", {}).get("errors") or []
            return {e["setting_name"]: e["reason"] for e in errors}

        for bad_ctrl in (
            "Acme contact@example.com\n",
            "\rAcme contact@example.com",
            "\tAcme contact@example.com",
            "\r\n",
            "\t",
        ):
            r = client.put(
                ENDPOINT,
                json={"expected_revision": 1, "values": {"SEC_USER_AGENT": bad_ctrl}},
            )
            assert r.status_code == 422, repr(bad_ctrl)
            assert _err_map(r)["SEC_USER_AGENT"] == "non_printable", repr(bad_ctrl)

        for bad_nbsp in (
            "\u00a0Acme contact@example.com",
            "Acme contact@example.com\u00a0",
            "\u00a0",
        ):
            r = client.put(
                ENDPOINT,
                json={"expected_revision": 1, "values": {"SEC_USER_AGENT": bad_nbsp}},
            )
            assert r.status_code == 422, repr(bad_nbsp)
            assert _err_map(r)["SEC_USER_AGENT"] == "non_ascii_header", repr(bad_nbsp)

        # Reserved placeholder domain is rejected identically to usable_edgar_identity
        r_reserved = client.put(
            ENDPOINT,
            json={
                "expected_revision": 1,
                "values": {"SEC_USER_AGENT": "Desk contact@example.com"},
            },
        )
        assert r_reserved.status_code == 422
        assert _err_map(r_reserved)["SEC_USER_AGENT"] == "invalid_sec_user_agent"

        # Plain ASCII leading/trailing spaces are normalized and saved cleanly
        r_ok = client.put(
            ENDPOINT,
            json={
                "expected_revision": 1,
                "values": {"SEC_USER_AGENT": "  AcmeResearch contact@acme-research.dev  "},
            },
        )
        assert r_ok.status_code == 200

    def test_marketplace_dns_hostname_and_github_only_token_rules_shared_across_put_and_probe(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Invalid DNS hostnames and non-GitHub-repo URL+token combos are rejected identically by PUT (merged config) and probe."""
        client, _store = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            rows={"PLUGIN_MARKETPLACE_URL": "https://gitlab.com/acme/plugins"},
            revision=3,
        )

        def _err_map(resp: Any) -> dict[str, str]:
            body = resp.json()
            errors = body.get("errors") or body.get("detail", {}).get("errors") or []
            return {e["setting_name"]: e["reason"] for e in errors}

        # 1. Invalid DNS hostnames rejected by both PUT and probe
        for bad_host_url in (
            "https://bad..host/catalog.tar.gz",
            "https://-bad.example.com/catalog.tar.gz",
            "https://bad-.example.com/catalog.tar.gz",
            "https://bad_host.example.com/catalog.tar.gz",
            "https://localhost/catalog.tar.gz",
            "https://127.0.0.1/catalog.tar.gz",
        ):
            r_put = client.put(
                ENDPOINT,
                json={"expected_revision": 3, "values": {"PLUGIN_MARKETPLACE_URL": bad_host_url}},
            )
            assert r_put.status_code == 422, bad_host_url
            assert _err_map(r_put)["PLUGIN_MARKETPLACE_URL"] == "invalid_marketplace_url", bad_host_url

            r_probe = client.post(
                f"{ENDPOINT}/test",
                json={
                    "target": "plugin_marketplace",
                    "values": {"PLUGIN_MARKETPLACE_URL": bad_host_url},
                },
            )
            assert r_probe.status_code == 200, bad_host_url
            assert r_probe.json()["verdict"] == "format_invalid", bad_host_url
            assert r_probe.json()["detail_code"] == "invalid_marketplace_url", bad_host_url

        # 2. Merged PUT adding a token onto an existing GitLab URL is rejected with token_requires_github_repo
        r_merged = client.put(
            ENDPOINT,
            json={
                "expected_revision": 3,
                "values": {"PLUGIN_MARKETPLACE_TOKEN": "ghp_bound_to_gitlab_0001"},
            },
        )
        assert r_merged.status_code == 422
        assert _err_map(r_merged)["PLUGIN_MARKETPLACE_TOKEN"] == "token_requires_github_repo"

        # 3. Direct PUT and probe binding a token to GitLab repo or direct archive URL are both rejected
        for non_gh_url in (
            "https://gitlab.com/acme/plugins",
            "https://cdn.example.com/catalog.tar.gz",
        ):
            r_put = client.put(
                ENDPOINT,
                json={
                    "expected_revision": 3,
                    "values": {
                        "PLUGIN_MARKETPLACE_URL": non_gh_url,
                        "PLUGIN_MARKETPLACE_TOKEN": "ghp_non_github_token_0001",
                    },
                },
            )
            assert r_put.status_code == 422, non_gh_url
            assert _err_map(r_put)["PLUGIN_MARKETPLACE_TOKEN"] == "token_requires_github_repo"

            r_probe = client.post(
                f"{ENDPOINT}/test",
                json={
                    "target": "plugin_marketplace",
                    "values": {
                        "PLUGIN_MARKETPLACE_URL": non_gh_url,
                        "PLUGIN_MARKETPLACE_TOKEN": "ghp_non_github_token_0001",
                    },
                },
            )
            assert r_probe.status_code == 200, non_gh_url
            assert r_probe.json()["verdict"] == "format_invalid"
            assert r_probe.json()["detail_code"] == "token_requires_github_repo"

    def test_public_marketplace_probe_streams_first_hop_status_for_archive_larger_than_1mib(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A public archive larger than 1 MiB returning first-hop HTTP 200 succeeds without reading the body."""
        import asyncio

        import httpx2

        from src.server.services.mcp_oauth.http import _CappedByteStream
        from src.server.utils.egress_guard import PinnedTarget

        body_read_chunks = 0
        stream_closed = False

        class _LargeArchiveStream(httpx2.AsyncByteStream):
            async def __aiter__(self):
                nonlocal body_read_chunks
                for _ in range(32):  # 32 * 64 KiB = 2 MiB (> 1 MiB probe cap)
                    body_read_chunks += 1
                    yield b"x" * (64 * 1024)

            async def aclose(self) -> None:
                nonlocal stream_closed
                stream_closed = True

        def _handler(request: httpx2.Request) -> httpx2.Response:
            return httpx2.Response(
                200,
                stream=_CappedByteStream(
                    _LargeArchiveStream(),
                    dc_probes._MARKETPLACE_PROBE_MAX_BYTES,
                    "cdn.example.com",
                ),
                request=request,
            )

        pinned_target = PinnedTarget(
            url="https://93.184.216.34/large-catalog.tar.gz",
            host="cdn.example.com",
            ip="93.184.216.34",
            authority="cdn.example.com",
        )

        async def _fake_pin(url: str) -> PinnedTarget:
            _ = url
            return pinned_target

        def _make_streaming_client(
            target: PinnedTarget, *, max_bytes: int, headers: dict[str, str] | None = None
        ) -> httpx2.AsyncClient:
            _ = (target, max_bytes, headers)
            return httpx2.AsyncClient(
                transport=httpx2.MockTransport(_handler),
                follow_redirects=False,
                trust_env=False,
            )

        monkeypatch.setattr(
            dc_probes,
            "pin_public_url",
            create_autospec(_ORIG_PIN_PUBLIC_URL, side_effect=_fake_pin),
        )
        monkeypatch.setattr(
            dc_probes,
            "pinned_stream_client",
            create_autospec(_ORIG_PINNED_STREAM_CLIENT, side_effect=_make_streaming_client),
        )

        res = asyncio.run(
            dc_probes.probe_plugin_marketplace("https://cdn.example.com/large-catalog.tar.gz")
        )
        assert res.ok is True
        assert res.verdict == "valid"
        assert res.detail_code == "marketplace_verified"
        assert body_read_chunks == 0
        assert stream_closed is True

    @pytest.mark.parametrize(
        ("env_key", "raw_val"),
        [
            ("SEC_USER_AGENT", "\r\n"),
            ("EDGAR_IDENTITY", "\t"),
            ("DALTON_SEC_USER_AGENT", "\u00a0"),
            ("DALTON_DATA_TASK_SEC_USER_AGENT", "\t\r\n\u00a0"),
        ],
    )
    def test_sec_control_or_nbsp_startup_env_shows_readonly_on_get_and_409_env_locked_on_put(
        self,
        monkeypatch: pytest.MonkeyPatch,
        env_key: str,
        raw_val: str,
    ) -> None:
        """Startup SEC alias holding only CR/LF, TAB, or NBSP locks SEC_USER_AGENT on BOTH GET and PUT."""
        client, fake_store = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            revision=3,
            env_at_start={env_key: raw_val},
        )
        r_get = client.get(ENDPOINT)
        assert r_get.status_code == 200
        fields = {f["name"]: f for f in r_get.json()["fields"]}
        sec_field = fields["SEC_USER_AGENT"]
        assert sec_field["source"] == "env"
        assert sec_field["readonly"] is True
        assert sec_field["locked_by_env_key"] == env_key

        r_put = client.put(
            ENDPOINT,
            json={
                "expected_revision": 3,
                "values": {"SEC_USER_AGENT": "Acme Research ops@acme.com"},
            },
        )
        assert r_put.status_code == 409
        body = r_put.json()
        assert body["code"] == "env_locked"
        assert body["setting_name"] == "SEC_USER_AGENT"
        assert "SEC_USER_AGENT" not in fake_store.rows
        assert fake_store.revision == 3

    @pytest.mark.parametrize(
        ("status_code", "expected_ok"),
        [
            (200, True),
            (204, False),
            (301, False),
            (302, False),
            (401, False),
            (404, False),
        ],
    )
    def test_github_token_marketplace_probe_accepts_only_200(
        self,
        monkeypatch: pytest.MonkeyPatch,
        status_code: int,
        expected_ok: bool,
    ) -> None:
        """Token-authenticated GitHub repo probe treats only HTTP 200 as valid (301/302/204 fail)."""
        import asyncio

        import httpx2

        from src.server.utils.egress_guard import PinnedTarget

        pinned_target = PinnedTarget(
            url="https://140.82.114.6/repos/acme/private-catalog/commits/HEAD?per_page=1",
            host="api.github.com",
            ip="140.82.114.6",
            authority="api.github.com",
        )

        async def _fake_pin(url: str) -> PinnedTarget:
            _ = url
            return pinned_target

        def _make_client(
            target: PinnedTarget, *, max_bytes: int, headers: dict[str, str] | None = None
        ) -> httpx2.AsyncClient:
            _ = (target, max_bytes, headers)
            return httpx2.AsyncClient(
                transport=httpx2.MockTransport(lambda req: httpx2.Response(status_code, request=req)),
                follow_redirects=False,
                trust_env=False,
            )

        monkeypatch.setattr(
            dc_probes,
            "pin_public_url",
            create_autospec(_ORIG_PIN_PUBLIC_URL, side_effect=_fake_pin),
        )
        monkeypatch.setattr(
            dc_probes,
            "pinned_stream_client",
            create_autospec(_ORIG_PINNED_STREAM_CLIENT, side_effect=_make_client),
        )

        token = "ghp_probe_status_check_token_999"
        res = asyncio.run(
            dc_probes.probe_plugin_marketplace("https://github.com/acme/private-catalog", token)
        )
        assert res.ok is expected_ok
        if expected_ok:
            assert res.verdict == "valid"
            assert res.detail_code == "marketplace_verified"
        else:
            assert res.verdict == "invalid_credentials"
        assert token not in (res.detail_code or "")

    @pytest.mark.parametrize(
        ("status_code", "expected_ok"),
        [
            (200, True),
            (302, True),
            (301, False),
            (204, False),
            (403, False),
        ],
    )
    def test_public_archive_marketplace_probe_accepts_200_and_302_only(
        self,
        monkeypatch: pytest.MonkeyPatch,
        status_code: int,
        expected_ok: bool,
    ) -> None:
        """Public archive probe accepts HTTP 200 and 302 only (rejects 301 and 204)."""
        import asyncio

        import httpx2

        from src.server.utils.egress_guard import PinnedTarget

        pinned_target = PinnedTarget(
            url="https://93.184.216.34/public-catalog.tar.gz",
            host="cdn.example.com",
            ip="93.184.216.34",
            authority="cdn.example.com",
        )

        async def _fake_pin(url: str) -> PinnedTarget:
            _ = url
            return pinned_target

        def _make_client(
            target: PinnedTarget, *, max_bytes: int, headers: dict[str, str] | None = None
        ) -> httpx2.AsyncClient:
            _ = (target, max_bytes, headers)
            return httpx2.AsyncClient(
                transport=httpx2.MockTransport(lambda req: httpx2.Response(status_code, request=req)),
                follow_redirects=False,
                trust_env=False,
            )

        monkeypatch.setattr(
            dc_probes,
            "pin_public_url",
            create_autospec(_ORIG_PIN_PUBLIC_URL, side_effect=_fake_pin),
        )
        monkeypatch.setattr(
            dc_probes,
            "pinned_stream_client",
            create_autospec(_ORIG_PINNED_STREAM_CLIENT, side_effect=_make_client),
        )

        res = asyncio.run(
            dc_probes.probe_plugin_marketplace("https://cdn.example.com/public-catalog.tar.gz")
        )
        assert res.ok is expected_ok
        if expected_ok:
            assert res.verdict == "valid"
            assert res.detail_code == "marketplace_verified"
        else:
            assert res.verdict == "invalid_credentials"

    def test_firecrawl_keep_slot_revision_mismatch_returns_409_instead_of_positional_apply(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Concurrent [A,B,C] -> [B,C,D] rejects stale keep_slot bound to old revision with 409."""
        client, fake_store = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            rows={
                "FIRECRAWL_API_KEY": "fc-key-A-0001",
                "FIRECRAWL_API_KEY_2": "fc-key-B-0002",
                "FIRECRAWL_API_KEY_3": "fc-key-C-0003",
            },
            revision=1,
        )

        # Initial GET binds slots to revision 1
        res_get1 = client.get(ENDPOINT)
        assert res_get1.status_code == 200
        fc1 = next(f for f in res_get1.json()["fields"] if f["name"] == "FIRECRAWL_API_KEY")
        assert [(s["slot"], s["revision"]) for s in fc1["slots"]] == [(1, 1), (2, 1), (3, 1)]

        # Admin 2 concurrently updates [A, B, C] -> [B, C, D] at revision 2
        res_concurrent = client.put(
            ENDPOINT,
            json={
                "expected_revision": 1,
                "values": {},
                "key_pools": {
                    "firecrawl_keys": [
                        {"keep_slot": 2, "source_revision": 1},
                        {"keep_slot": 3, "source_revision": 1},
                        {"value": "fc-key-D-0004"},
                    ]
                },
            },
        )
        assert res_concurrent.status_code == 200
        assert res_concurrent.json()["revision"] == 2
        assert fake_store.rows["FIRECRAWL_API_KEY"] == "fc-key-B-0002"
        assert fake_store.rows["FIRECRAWL_API_KEY_2"] == "fc-key-C-0003"
        assert fake_store.rows["FIRECRAWL_API_KEY_3"] == "fc-key-D-0004"

        # Stale draft attempts to submit rev-1 keep_slot references against rev-2 -> 409 conflict
        res_stale = client.put(
            ENDPOINT,
            json={
                "expected_revision": 2,
                "values": {},
                "key_pools": {
                    "firecrawl_keys": [
                        {"keep_slot": 2, "source_revision": 1},
                        {"keep_slot": 3, "source_revision": 1},
                        {"value": "fc-key-E-0005"},
                    ]
                },
            },
        )
        assert res_stale.status_code == 409
        body_409 = res_stale.json()
        assert body_409["code"] == "revision_conflict"
        assert body_409["setting_name"] == "FIRECRAWL_API_KEY"
        assert body_409["current_revision"] == 2
        # Pool in DB must remain untouched [B, C, D]
        assert fake_store.rows["FIRECRAWL_API_KEY"] == "fc-key-B-0002"
        assert fake_store.rows["FIRECRAWL_API_KEY_2"] == "fc-key-C-0003"
        assert fake_store.rows["FIRECRAWL_API_KEY_3"] == "fc-key-D-0004"

        # Re-selecting against current revision 2 succeeds cleanly
        res_ok = client.put(
            ENDPOINT,
            json={
                "expected_revision": 2,
                "values": {},
                "key_pools": {
                    "firecrawl_keys": [
                        {"keep_slot": 1, "source_revision": 2},
                        {"value": "fc-key-E-0005"},
                    ]
                },
            },
        )
        assert res_ok.status_code == 200
        assert res_ok.json()["revision"] == 3
        assert fake_store.rows["FIRECRAWL_API_KEY"] == "fc-key-B-0002"
        assert fake_store.rows["FIRECRAWL_API_KEY_2"] == "fc-key-E-0005"
        assert "FIRECRAWL_API_KEY_3" not in fake_store.rows

    def test_firecrawl_keep_slot_rejects_missing_or_null_source_revision_without_mutating_pool(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """keep_slot without source_revision or with source_revision=null is rejected and leaves pool unchanged."""
        client, fake_store = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            rows={
                "FIRECRAWL_API_KEY": "fc-key-B-0002",
                "FIRECRAWL_API_KEY_2": "fc-key-C-0003",
                "FIRECRAWL_API_KEY_3": "fc-key-D-0004",
            },
            revision=2,
        )
        before_rows = dict(fake_store.rows)

        # 1. Missing source_revision
        res_missing = client.put(
            ENDPOINT,
            json={
                "expected_revision": 2,
                "values": {},
                "key_pools": {
                    "firecrawl_keys": [
                        {"keep_slot": 1},
                        {"keep_slot": 3},
                    ]
                },
            },
        )
        assert res_missing.status_code in (409, 422)
        assert fake_store.rows == before_rows
        assert fake_store.revision == 2

        # 2. Explicit null source_revision
        res_null = client.put(
            ENDPOINT,
            json={
                "expected_revision": 2,
                "values": {},
                "key_pools": {
                    "firecrawl_keys": [
                        {"keep_slot": 1, "source_revision": None},
                        {"keep_slot": 3, "source_revision": None},
                    ]
                },
            },
        )
        assert res_null.status_code in (409, 422)
        assert fake_store.rows == before_rows
        assert fake_store.revision == 2

    def test_get_search_routing_runtime_applied_pending_and_everflow_missing_primary(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GET reports runtime-applied search routing (not DB drafts) and flags Everflow missing primary key."""
        from src.config import tool_settings
        from src.server.app import setup as server_setup

        orig_get_search_api = tool_settings.get_search_api
        monkeypatch.setattr(server_setup, "agent_config", None)

        # 1. Core default search_api='tavily' with Bocha & Exa applied in runtime os.environ -> Bocha wins
        monkeypatch.setattr(
            tool_settings,
            "get_search_api",
            create_autospec(orig_get_search_api, return_value="tavily"),
        )
        monkeypatch.setenv("BOCHA_API_KEY", "bocha-test-key-0001")
        monkeypatch.setenv("EXA_API_KEY", "exa-test-key-0001")
        client, _ = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            profile="core",
            rows={
                "BOCHA_API_KEY": "bocha-test-key-0001",
                "EXA_API_KEY": "exa-test-key-0001",
            },
            revision=2,
        )
        res = client.get(ENDPOINT)
        assert res.status_code == 200
        routing = res.json()["search_routing"]
        assert routing["configured_search_api"] == "tavily"
        assert routing["primary_provider"] == "bocha"
        assert routing["primary_display_name"] == "Bocha"
        assert routing["providers"]["bocha"]["status"] == "primary"
        assert routing["providers"]["bocha"]["primary"] is True
        assert routing["providers"]["bocha"]["selectable"] is True
        assert routing["providers"]["exa"]["status"] == "selectable"
        assert routing["providers"]["exa"]["primary"] is False
        assert routing["providers"]["exa"]["selectable"] is True
        assert routing["providers"]["tavily"]["status"] == "standby"
        assert routing["providers"]["serper"]["status"] == "standby"
        assert routing["providers"]["parallel"]["status"] == "standby"

        # 2. Custom search_api='exa' with Bocha and Exa applied -> Exa wins
        monkeypatch.setattr(
            tool_settings,
            "get_search_api",
            create_autospec(orig_get_search_api, return_value="exa"),
        )
        res_custom = client.get(ENDPOINT)
        assert res_custom.status_code == 200
        routing_custom = res_custom.json()["search_routing"]
        assert routing_custom["configured_search_api"] == "exa"
        assert routing_custom["primary_provider"] == "exa"
        assert routing_custom["providers"]["exa"]["status"] == "primary"
        assert routing_custom["providers"]["bocha"]["status"] == "selectable"

        # 3. Newly saved Bocha key still pending apply (in DB rows, NOT yet in runtime os.environ) -> NOT primary yet
        monkeypatch.delenv("BOCHA_API_KEY", raising=False)
        monkeypatch.delenv("EXA_API_KEY", raising=False)
        monkeypatch.setattr(
            tool_settings,
            "get_search_api",
            create_autospec(orig_get_search_api, return_value="tavily"),
        )
        client_pending, _ = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            profile="core",
            rows={"BOCHA_API_KEY": "bocha-pending-apply-0001"},
            revision=3,
        )
        res_pending = client_pending.get(ENDPOINT)
        assert res_pending.status_code == 200
        routing_pending = res_pending.json()["search_routing"]
        assert routing_pending["primary_provider"] is None
        assert routing_pending["primary_display_name"] is None
        assert routing_pending["providers"]["bocha"]["status"] == "standby"

        # Once runtime applies BOCHA_API_KEY into os.environ, GET reflects Bocha as active primary
        monkeypatch.setenv("BOCHA_API_KEY", "bocha-pending-apply-0001")
        res_applied = client_pending.get(ENDPOINT)
        assert res_applied.status_code == 200
        assert res_applied.json()["search_routing"]["primary_provider"] == "bocha"

        # 4. Everflow missing GEMINI_API_KEY (and other keys) -> primary_provider is None (unavailable)
        monkeypatch.delenv("BOCHA_API_KEY", raising=False)
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.setattr(
            tool_settings,
            "get_search_api",
            create_autospec(orig_get_search_api, return_value="gemini_grounding"),
        )
        client_ef, _ = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            profile="everflow",
            rows={},
            revision=0,
        )
        res_ef_missing = client_ef.get(ENDPOINT)
        assert res_ef_missing.status_code == 200
        routing_ef_missing = res_ef_missing.json()["search_routing"]
        assert routing_ef_missing["configured_search_api"] == "gemini_grounding"
        assert routing_ef_missing["primary_provider"] is None
        assert routing_ef_missing["primary_display_name"] is None
        assert routing_ef_missing["providers"]["gemini_grounding"]["status"] == "standby"

        # Once GEMINI_API_KEY is present in runtime env, Everflow reports Gemini Grounding as active primary
        monkeypatch.setenv("GEMINI_API_KEY", "gemini-test-key-0001")
        res_ef_ready = client_ef.get(ENDPOINT)
        assert res_ef_ready.status_code == 200
        routing_ef_ready = res_ef_ready.json()["search_routing"]
        assert routing_ef_ready["primary_provider"] == "gemini_grounding"
        assert routing_ef_ready["primary_display_name"] == "Gemini Grounding"
        assert routing_ef_ready["providers"]["gemini_grounding"]["status"] == "primary"

    def test_cloud_sandbox_first_web_write_with_existing_computers_requires_rotation_confirm(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Any substantive cloud key write (including .env -> web first write) requires confirmation when cloud computers exist."""
        client, fake_store = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            profile="core",
            rows={"SANDBOX_PROVIDER": "docker"},
            revision=4,
            cloud_computers={"daytona": 2},
            yaml_sandbox={"provider": "docker"},
        )

        # First write to DAYTONA_API_KEY (previously unset in DB, e.g. migrating from .env) -> 409
        res_409 = client.put(
            ENDPOINT,
            json={
                "expected_revision": 4,
                "values": {"DAYTONA_API_KEY": "daytona-migrated-key-0001"},
            },
        )
        assert res_409.status_code == 409
        body_409 = res_409.json()
        assert body_409["code"] == "cloud_computers_reconnect_at_risk"
        assert body_409["setting_name"] == "DAYTONA_API_KEY"
        assert body_409["affected_computers"] == 2
        assert "DAYTONA_API_KEY" not in fake_store.rows

        # Confirming succeeds and writes the key
        res_ok = client.put(
            ENDPOINT,
            json={
                "expected_revision": 4,
                "values": {"DAYTONA_API_KEY": "daytona-migrated-key-0001"},
                "confirm_cloud_key_rotation": True,
            },
        )
        assert res_ok.status_code == 200
        assert res_ok.json()["revision"] == 5
        assert fake_store.rows["DAYTONA_API_KEY"] == "daytona-migrated-key-0001"

        # No-op re-submit of identical value is not a substantive mutation -> succeeds without confirm
        res_noop = client.put(
            ENDPOINT,
            json={
                "expected_revision": 5,
                "values": {"DAYTONA_API_KEY": "daytona-migrated-key-0001"},
            },
        )
        assert res_noop.status_code == 200
        assert res_noop.json()["revision"] == 5

    def test_card_d_boolean_switches_share_runtime_resolver_across_defaults_empty_truthy_and_host_mode(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GET effective_value and runtime switch accessors share the exact same resolver."""
        from src.dalton.capabilities import CapabilityId, has_capability

        def _assert_parity(client: TestClient) -> dict[str, dict[str, Any]]:
            res = client.get(ENDPOINT)
            assert res.status_code == 200
            by_name = {f["name"]: f for f in res.json()["fields"]}
            assert (
                by_name["DALTON_ARTIFACT_PUBLISHING_ENABLED"]["effective_value"]
                is dalton_settings.is_artifact_publishing_enabled()
            )
            assert (
                by_name["DALTON_CAP_COLLEAGUE_SHARING"]["effective_value"]
                is has_capability(CapabilityId.COLLEAGUE_SHARING)
            )
            if has_capability(CapabilityId.COLLEAGUE_SHARING):
                assert (
                    by_name["DALTON_COLLEAGUE_DISPATCH_ENABLED"]["effective_value"]
                    is dalton_settings.is_colleague_dispatch_enabled()
                )
                assert by_name["DALTON_COLLEAGUE_DISPATCH_ENABLED"]["owner_enabled"] is True
            else:
                assert "DALTON_COLLEAGUE_DISPATCH_ENABLED" not in by_name
            assert (
                by_name["DALTON_BUDGET_GATE"]["effective_value"]
                is dalton_settings.is_budget_gate_enabled()
            )
            return by_name

        # 1. Core profile defaults (all unset, HOST_MODE='oss')
        monkeypatch.setattr(dalton_settings, "HOST_MODE", "oss")
        client_core, _ = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            profile="core",
            rows={},
            revision=0,
        )
        core_by_name = _assert_parity(client_core)
        assert core_by_name["DALTON_ARTIFACT_PUBLISHING_ENABLED"]["source"] == "unset"
        assert core_by_name["DALTON_ARTIFACT_PUBLISHING_ENABLED"]["effective_value"] is True
        assert core_by_name["DALTON_CAP_COLLEAGUE_SHARING"]["effective_value"] is False
        assert "DALTON_COLLEAGUE_DISPATCH_ENABLED" not in core_by_name
        assert core_by_name["DALTON_BUDGET_GATE"]["effective_value"] is False

        # 2. Everflow profile defaults (all unset)
        client_ef, _ = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            profile="everflow",
            rows={},
            revision=0,
        )
        ef_by_name = _assert_parity(client_ef)
        assert ef_by_name["DALTON_ARTIFACT_PUBLISHING_ENABLED"]["effective_value"] is False
        assert ef_by_name["DALTON_CAP_COLLEAGUE_SHARING"]["effective_value"] is True
        assert ef_by_name["DALTON_COLLEAGUE_DISPATCH_ENABLED"]["effective_value"] is False
        assert ef_by_name["DALTON_BUDGET_GATE"]["effective_value"] is False

        # 3. Explicit empty string in startup env (Core): artifact publishing evaluates to False (matching runtime)
        monkeypatch.setenv("DALTON_ARTIFACT_PUBLISHING_ENABLED", "")
        monkeypatch.setenv("DALTON_CAP_COLLEAGUE_SHARING", "")
        client_empty_env, _ = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            profile="core",
            env_at_start={
                "DALTON_ARTIFACT_PUBLISHING_ENABLED": "",
                "DALTON_CAP_COLLEAGUE_SHARING": "",
            },
            rows={},
            revision=0,
        )
        empty_by_name = _assert_parity(client_empty_env)
        assert empty_by_name["DALTON_ARTIFACT_PUBLISHING_ENABLED"]["effective_value"] is False
        assert dalton_settings.is_artifact_publishing_enabled() is False
        assert empty_by_name["DALTON_CAP_COLLEAGUE_SHARING"]["effective_value"] is False

        # 4. Env truthy forms (ON / YES / yes / 1) with HOST_MODE='oss'
        env_truthy = {
            "DALTON_CAP_COLLEAGUE_SHARING": "ON",
            "DALTON_ARTIFACT_PUBLISHING_ENABLED": "YES",
            "DALTON_COLLEAGUE_DISPATCH_ENABLED": "yes",
            "DALTON_BUDGET_GATE": "1",
        }
        for k, v in env_truthy.items():
            monkeypatch.setenv(k, v)
        client_env, _ = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            profile="core",
            env_at_start=env_truthy,
            rows={},
            revision=0,
        )
        env_by_name = _assert_parity(client_env)
        for key in env_truthy:
            assert env_by_name[key]["source"] == "env"
            assert env_by_name[key]["readonly"] is True
            assert env_by_name[key]["effective_value"] is True

        # 5. HOST_MODE='platform' gates DALTON_BUDGET_GATE=1 to False in both runtime and GET
        monkeypatch.setattr(dalton_settings, "HOST_MODE", "platform")
        platform_by_name = _assert_parity(client_env)
        assert platform_by_name["DALTON_BUDGET_GATE"]["effective_value"] is False
        assert dalton_settings.is_budget_gate_enabled() is False

        # 6. Unapplied DB draft (saved in DB, not yet in os.environ) must not flip GET ahead of runtime
        monkeypatch.setattr(dalton_settings, "HOST_MODE", "oss")
        for key in env_truthy:
            monkeypatch.delenv(key, raising=False)
        client_unapplied, _ = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            profile="everflow",
            env_at_start={},
            rows={"DALTON_ARTIFACT_PUBLISHING_ENABLED": "true", "DALTON_BUDGET_GATE": "1"},
            revision=2,
        )
        unapplied_by_name = _assert_parity(client_unapplied)
        assert unapplied_by_name["DALTON_ARTIFACT_PUBLISHING_ENABLED"]["source"] == "saved"
        assert unapplied_by_name["DALTON_ARTIFACT_PUBLISHING_ENABLED"]["effective_value"] is False
        assert unapplied_by_name["DALTON_BUDGET_GATE"]["effective_value"] is False

    def test_get_reports_pending_apply_and_applied_revision_until_runtime_refresh_confirms(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GET keeps pending_apply=True and applied_revision<revision until runtime apply finishes."""
        import asyncio

        client, fake_store = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            profile="core",
            rows={},
            revision=0,
        )
        # Initial state: rev 0 applied
        get0 = client.get(ENDPOINT)
        assert get0.status_code == 200
        assert get0.json()["revision"] == 0
        assert get0.json()["applied_revision"] == 0
        assert get0.json()["pending_apply"] is False

        # Save succeeds in DB but local refresh fails -> PUT returns pending_apply=True
        monkeypatch.setattr(
            setup_apply,
            "refresh",
            create_autospec(_ORIG_SETUP_REFRESH, side_effect=RuntimeError("deferred")),
        )
        put1 = client.put(
            ENDPOINT,
            json={"expected_revision": 0, "values": {"BRAND_NAME": "AcmeCore"}},
        )
        assert put1.status_code == 200
        assert put1.json()["revision"] == 1
        assert put1.json()["pending_apply"] is True

        # Subsequent GET before runtime finishes applying still reports pending_apply=True
        get1 = client.get(ENDPOINT)
        assert get1.status_code == 200
        assert get1.json()["revision"] == 1
        assert get1.json()["applied_revision"] == 0
        assert get1.json()["pending_apply"] is True

        # Once runtime refresh hook completes for revision 1, GET clears pending_apply
        state = dc_hooks.DaltonReadState(
            revision=1,
            rows=dict(fake_store.rows),
        )
        asyncio.run(dc_hooks.notify_dalton_refreshed(state, {"BRAND_NAME"}, fake_store.rows))

        get2 = client.get(ENDPOINT)
        assert get2.status_code == 200
        assert get2.json()["revision"] == 1
        assert get2.json()["applied_revision"] == 1
        assert get2.json()["pending_apply"] is False

    def test_get_aggregates_multi_worker_applied_revisions_before_clearing_pending_apply(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GET keeps pending_apply=True when one worker applied rev 1 while another active worker is still at rev 0."""
        import asyncio
        import time
        import redis.asyncio as aioredis
        from src.utils.cache.redis_cache import RedisCacheClient

        shared_hash: dict[str, str] = {}

        fake_redis = create_autospec(aioredis.Redis, instance=True)

        async def _hset(name: str, key: str, value: str) -> int:
            assert name == dc_worker_status.WORKER_APPLIED_HASH_KEY
            shared_hash[key] = value
            return 1

        async def _hgetall(name: str) -> dict[str, str]:
            assert name == dc_worker_status.WORKER_APPLIED_HASH_KEY
            return dict(shared_hash)

        async def _hdel(name: str, *keys: str) -> int:
            assert name == dc_worker_status.WORKER_APPLIED_HASH_KEY
            removed = 0
            for k in keys:
                if k in shared_hash:
                    del shared_hash[k]
                    removed += 1
            return removed

        async def _expire(name: str, ttl: int) -> bool:
            assert name == dc_worker_status.WORKER_APPLIED_HASH_KEY
            assert ttl > 0
            return True

        fake_redis.hset.side_effect = _hset
        fake_redis.hgetall.side_effect = _hgetall
        fake_redis.hdel.side_effect = _hdel
        fake_redis.expire.side_effect = _expire

        fake_cache = create_autospec(RedisCacheClient, instance=True)
        fake_cache.enabled = True
        fake_cache.client = fake_redis

        monkeypatch.setattr(
            dc_worker_status,
            "get_cache_client",
            create_autospec(_ORIG_GET_CACHE_CLIENT, return_value=fake_cache),
        )

        client, _ = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            profile="core",
            rows={"BRAND_NAME": "AcmeCore"},
            revision=1,
        )

        now = time.time()
        # Worker A failed to apply rev 1 (still at rev 0, unapplied=True); Worker C has an expired heartbeat
        asyncio.run(
            dc_worker_status.report_worker_applied_state(
                applied_revision=0,
                unapplied=True,
                worker_id="host:worker-a",
                now=now,
            )
        )
        asyncio.run(
            dc_worker_status.report_worker_applied_state(
                applied_revision=0,
                unapplied=True,
                worker_id="host:worker-stale",
                now=now - dc_worker_status.WORKER_HEARTBEAT_TTL_SECONDS - 30.0,
            )
        )

        # GET lands on Worker B, which HAS already applied rev 1 locally
        monkeypatch.setattr(
            dc_worker_status,
            "get_worker_id",
            create_autospec(_ORIG_GET_WORKER_ID, return_value="host:worker-b"),
        )
        dc_snapshot.mark_applied_revision(1)

        get_mixed = client.get(ENDPOINT)
        assert get_mixed.status_code == 200
        body_mixed = get_mixed.json()
        assert body_mixed["revision"] == 1
        assert body_mixed["applied_revision"] == 0
        assert body_mixed["pending_apply"] is True
        # Stale worker entry was pruned during aggregation
        assert "host:worker-stale" not in shared_hash

        # Once Worker A also applies rev 1 and reports healthy heartbeat, GET clears pending_apply
        asyncio.run(
            dc_worker_status.report_worker_applied_state(
                applied_revision=1,
                unapplied=False,
                worker_id="host:worker-a",
                now=time.time(),
            )
        )
        get_synced = client.get(ENDPOINT)
        assert get_synced.status_code == 200
        body_synced = get_synced.json()
        assert body_synced["revision"] == 1
        assert body_synced["applied_revision"] == 1
        assert body_synced["pending_apply"] is False

    def test_search_routing_and_web_search_tool_agree_on_padded_gemini_grounding_and_unregistered_provider(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GET search routing and get_web_search_tool share provider trimming and runtime registry checks."""
        from types import SimpleNamespace

        from src.config import tool_settings
        from src.server.app import setup as server_setup
        from src.tools.web.manifest import get_web_providers
        from src.tools.web.search import _PROVIDER_BUILDERS, get_web_search_tool

        orig_get_dict = tool_settings._get_agent_config_dict
        monkeypatch.setattr(server_setup, "agent_config", None)
        get_web_providers.cache_clear()

        # 1. Runtime config with whitespace-padded " gemini_grounding " + GEMINI_API_KEY set:
        # both GET and get_web_search_tool resolve Gemini Grounding from the same runtime registries.
        runtime_cfg: dict[str, Any] = {"search_api": " gemini_grounding "}
        monkeypatch.setattr(
            tool_settings,
            "_get_agent_config_dict",
            create_autospec(orig_get_dict, side_effect=lambda: dict(runtime_cfg)),
        )
        monkeypatch.setenv("GEMINI_API_KEY", "gemini-padded-test-key-0001")
        client, _ = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            profile="everflow",
            rows={},
            revision=0,
        )

        res_padded = client.get(ENDPOINT)
        assert res_padded.status_code == 200
        routing_padded = res_padded.json()["search_routing"]
        assert routing_padded["configured_search_api"] == "gemini_grounding"
        assert routing_padded["primary_provider"] == "gemini_grounding"
        assert routing_padded["primary_display_name"] == "Gemini Grounding"
        assert routing_padded["providers"]["gemini_grounding"]["status"] == "primary"
        assert "gemini_grounding" in get_web_providers()
        assert "gemini_grounding" in _PROVIDER_BUILDERS

        tool_padded = get_web_search_tool(max_search_results=3)
        assert tool_padded.name == "WebSearch"
        assert "该搜索不区分 topic" in (tool_padded.description or "")

        # 2. Same runtime config when GEMINI_API_KEY is absent -> GET marks primary unavailable
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        res_missing_key = client.get(ENDPOINT)
        assert res_missing_key.status_code == 200
        assert res_missing_key.json()["search_routing"]["primary_provider"] is None

        # 3. Runtime config pointing to an unregistered provider -> GET reports None and tool raises ValueError
        runtime_cfg["search_api"] = " unknown_provider "
        get_web_providers.cache_clear()
        res_unknown = client.get(ENDPOINT)
        assert res_unknown.status_code == 200
        assert res_unknown.json()["search_routing"]["primary_provider"] is None
        with pytest.raises(ValueError, match="Unsupported search engine: unknown_provider"):
            get_web_search_tool(max_search_results=3)

        # 4. Runtime registry has search_api="tavily" while agent_config.search_api=" gemini_grounding ":
        # GET does NOT synthesize unregistered gemini_grounding, matching runtime registries.
        runtime_cfg["search_api"] = "tavily"
        monkeypatch.setenv("GEMINI_API_KEY", "gemini-padded-test-key-0001")
        monkeypatch.setattr(
            server_setup,
            "agent_config",
            SimpleNamespace(search_api=" gemini_grounding "),
        )
        get_web_providers.cache_clear()
        assert "gemini_grounding" not in get_web_providers()
        assert "gemini_grounding" not in _PROVIDER_BUILDERS
        res_unregistered = client.get(ENDPOINT)
        assert res_unregistered.status_code == 200
        routing_unregistered = res_unregistered.json()["search_routing"]
        assert "gemini_grounding" not in routing_unregistered["providers"]
        assert routing_unregistered["primary_provider"] is None

    def test_persistent_db_read_failure_in_refresh_renews_worker_heartbeat_and_keeps_pending_apply(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A worker failing before reading a snapshot renews its heartbeat with its last applied revision."""
        import asyncio

        shared_hash, _, _ = _install_fake_worker_redis(monkeypatch)
        clock = {"now": 1000.0}
        monkeypatch.setattr(
            dc_worker_status.time,
            "time",
            create_autospec(dc_worker_status.time.time, side_effect=lambda: clock["now"]),
        )

        # Worker A starts applied at rev 0 and publishes an initial heartbeat at t=1000.0
        monkeypatch.setattr(
            dc_worker_status,
            "get_worker_id",
            create_autospec(_ORIG_GET_WORKER_ID, return_value="host:worker-a"),
        )
        dc_snapshot.mark_applied_revision(0)
        asyncio.run(
            dc_worker_status.report_worker_applied_state(
                applied_revision=0,
                unapplied=False,
                worker_id="host:worker-a",
                now=clock["now"],
            )
        )

        # Worker A's DB snapshot read fails continuously across >180s (t=1060, 1120, 1180, 1240)
        orig_read_rows = setup_apply._read_rows
        monkeypatch.setattr(
            setup_apply,
            "_read_rows",
            create_autospec(orig_read_rows, side_effect=RuntimeError("db read timeout")),
        )
        for next_ts in (1060.0, 1120.0, 1180.0, 1240.0):
            clock["now"] = next_ts
            with pytest.raises(RuntimeError, match="db read timeout"):
                asyncio.run(setup_apply.refresh())

        # Verify Worker A's heartbeat was renewed at t=1240 with applied_revision=0 and unapplied=True
        parsed_a = dc_worker_status._parse_worker_entry(shared_hash["host:worker-a"])
        assert parsed_a == (0, True, 1240.0)

        # At t=1250 (>180s after initial t=1000), Worker B has applied rev 1 and responds to GET:
        # Worker A must still be counted (not expired out), so pending_apply remains True.
        clock["now"] = 1250.0
        client, _ = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            profile="core",
            rows={"BRAND_NAME": "AcmeCore"},
            revision=1,
        )
        monkeypatch.setattr(
            dc_worker_status,
            "get_worker_id",
            create_autospec(_ORIG_GET_WORKER_ID, return_value="host:worker-b"),
        )
        dc_snapshot.mark_applied_revision(1)

        res = client.get(ENDPOINT)
        assert res.status_code == 200
        body = res.json()
        assert "host:worker-a" in shared_hash
        assert body["revision"] == 1
        assert body["applied_revision"] == 0
        assert body["pending_apply"] is True

    def test_worker_aggregation_unavailable_timeout_or_error_keeps_pending_apply(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Redis disabled, query timeout, or aggregation error all keep pending_apply=True."""
        import asyncio
        import redis.asyncio as aioredis
        from src.utils.cache.redis_cache import RedisCacheClient

        client, _ = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            profile="core",
            rows={"BRAND_NAME": "AcmeCore"},
            revision=1,
        )
        dc_snapshot.mark_applied_revision(1)

        # 1. Redis disabled / client None -> treated as unconfirmed, never cleared by local worker state
        disabled_cache = create_autospec(RedisCacheClient, instance=True)
        disabled_cache.enabled = False
        disabled_cache.client = None
        monkeypatch.setattr(
            dc_worker_status,
            "get_cache_client",
            create_autospec(_ORIG_GET_CACHE_CLIENT, return_value=disabled_cache),
        )
        assert asyncio.run(
            dc_worker_status.aggregate_worker_applied_state(
                local_applied_revision=1,
                local_unapplied=False,
            )
        ) == (1, True)
        get_disabled = client.get(ENDPOINT)
        assert get_disabled.status_code == 200
        assert get_disabled.json()["pending_apply"] is True

        # 2. Redis query timeout during hgetall -> treated as unconfirmed
        timeout_redis = create_autospec(aioredis.Redis, instance=True)
        timeout_redis.hset.return_value = 1
        timeout_redis.expire.return_value = True
        timeout_redis.hgetall.side_effect = TimeoutError("redis query timed out")
        timeout_cache = create_autospec(RedisCacheClient, instance=True)
        timeout_cache.enabled = True
        timeout_cache.client = timeout_redis
        monkeypatch.setattr(
            dc_worker_status,
            "get_cache_client",
            create_autospec(_ORIG_GET_CACHE_CLIENT, return_value=timeout_cache),
        )
        get_timeout = client.get(ENDPOINT)
        assert get_timeout.status_code == 200
        assert get_timeout.json()["pending_apply"] is True

        # 3. Redis error during hset -> treated as unconfirmed for both GET and PUT
        err_redis = create_autospec(aioredis.Redis, instance=True)
        err_redis.hset.side_effect = RuntimeError("redis connection refused")
        err_cache = create_autospec(RedisCacheClient, instance=True)
        err_cache.enabled = True
        err_cache.client = err_redis
        monkeypatch.setattr(
            dc_worker_status,
            "get_cache_client",
            create_autospec(_ORIG_GET_CACHE_CLIENT, return_value=err_cache),
        )
        get_err = client.get(ENDPOINT)
        assert get_err.status_code == 200
        assert get_err.json()["pending_apply"] is True

        put_err = client.put(
            ENDPOINT,
            json={"expected_revision": 1, "values": {"BRAND_NAME": "AcmeCore2"}},
        )
        assert put_err.status_code == 200
        assert put_err.json()["revision"] == 2
        assert put_err.json()["pending_apply"] is True

    def test_put_uses_worker_aggregation_and_keeps_pending_apply_when_peer_worker_lags(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """PUT returns pending_apply=True when saving worker applied rev 1 but another active worker is still at rev 0."""
        import asyncio
        import time

        _install_fake_worker_redis(monkeypatch)
        now = time.time()

        # Worker A is active at rev 0
        asyncio.run(
            dc_worker_status.report_worker_applied_state(
                applied_revision=0,
                unapplied=False,
                worker_id="host:worker-a",
                now=now,
            )
        )

        # Worker B handles PUT and applies rev 1 locally without error
        client, _ = self._setup_batch2_env(
            monkeypatch,
            max_batch=2,
            profile="core",
            rows={},
            revision=0,
        )
        monkeypatch.setattr(
            dc_worker_status,
            "get_worker_id",
            create_autospec(_ORIG_GET_WORKER_ID, return_value="host:worker-b"),
        )

        put1 = client.put(
            ENDPOINT,
            json={"expected_revision": 0, "values": {"BRAND_NAME": "AcmeCore"}},
        )
        assert put1.status_code == 200
        body1 = put1.json()
        assert body1["revision"] == 1
        assert body1["warnings"] == []
        assert body1["pending_apply"] is True

        # Once Worker A also catches up to rev 1, subsequent GET confirms pending_apply=False
        asyncio.run(
            dc_worker_status.report_worker_applied_state(
                applied_revision=1,
                unapplied=False,
                worker_id="host:worker-a",
                now=time.time(),
            )
        )
        get_after = client.get(ENDPOINT)
        assert get_after.status_code == 200
        assert get_after.json()["applied_revision"] == 1
        assert get_after.json()["pending_apply"] is False



class TestBatch3Step3aDeploymentCredentials:
    """Step 3a contract tests: Batch 3 gate, EVERFLOW profile scope, discord_bot group/probe,
    channel capability prerequisites, numeric/URL validation, and POST /internal/runtime-credentials."""

    def _patch_probe_client(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        response: Any = None,
        side_effect: Any = None,
    ) -> Any:
        import httpx

        mock_client = create_autospec(httpx.AsyncClient, instance=True)
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = False
        if side_effect is not None:
            mock_client.get.side_effect = side_effect
        else:
            mock_client.get.return_value = response
        monkeypatch.setattr(
            dc_probes,
            "create_probe_http_client",
            create_autospec(_ORIG_CREATE_PROBE_HTTP_CLIENT, return_value=mock_client),
        )
        return mock_client

    def test_default_max_batch_2_gates_batch3_fields_and_discord_probe(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Step 4d opens Batch 4 by default; verify rollback to DEFAULT_MAX_BATCH == 2 gates Batch 3.
        assert dc_catalog.DEFAULT_MAX_BATCH == 4
        monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 2)
        key_specs.cache_clear()
        monkeypatch.setenv("DALTON_PROFILE", "everflow")
        fake_db = _FakeEncryptedStore(revision=0)
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        client = _make_client()

        # GET omits all 17 Batch 3 fields while DEFAULT_MAX_BATCH == 2
        g = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g.status_code == 200
        names = {f["name"] for f in g.json()["fields"]}
        assert "DALTON_DISCORD_BOT_TOKEN" not in names
        assert "DALTON_CAP_CHANNEL_GATEWAY" not in names
        assert "WEB_BASE_URL" not in names

        # PUT rejects Batch 3 fields as unknown_setting
        p = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 0,
                "values": {"DALTON_DISCORD_BOT_TOKEN": "test-secret-not-real-disc-0001"},
            },
        )
        assert p.status_code == 422
        assert p.json()["errors"] == [{"setting_name": "_unknown", "reason": "unknown_setting"}]

        # POST /test rejects target="discord_bot" while DEFAULT_MAX_BATCH == 2
        t = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "target": "discord_bot",
                "values": {"DALTON_DISCORD_BOT_TOKEN": "test-secret-not-real-disc-0001"},
            },
        )
        assert t.status_code == 422
        assert t.json()["errors"] == [{"setting_name": "_unknown", "reason": "unknown_setting"}]

    def test_batch3_everflow_only_profile_gate_and_field_validations(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 3)
        key_specs.cache_clear()
        fake_db = _FakeEncryptedStore(revision=0)
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        monkeypatch.setattr(
            setup_apply,
            "refresh",
            create_autospec(setup_apply.refresh, return_value={}),
        )
        monkeypatch.setattr(
            setup_follow,
            "publish_changed",
            create_autospec(setup_follow.publish_changed, return_value=None),
        )
        _patch_local_admin(monkeypatch)
        client = _make_client()

        # Core profile hides all 17 Batch 3 fields even when DEFAULT_MAX_BATCH == 3
        monkeypatch.setenv("DALTON_PROFILE", "core")
        g_core = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g_core.status_code == 200
        core_names = {f["name"] for f in g_core.json()["fields"]}
        for spec in dc_catalog.BATCH3_FIELD_SPECS:
            assert spec.name not in core_names

        # Everflow profile exposes all 17 Batch 3 fields
        monkeypatch.setenv("DALTON_PROFILE", "everflow")
        g_ef = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g_ef.status_code == 200
        ef_fields = {f["name"]: f for f in g_ef.json()["fields"]}
        for spec in dc_catalog.BATCH3_FIELD_SPECS:
            assert spec.name in ef_fields
        for cap_key in (
            "DALTON_CAP_CHANNEL_GATEWAY",
            "DALTON_CAP_CHANNEL_FEISHU",
            "DALTON_CAP_CHANNEL_DISCORD",
            "DALTON_CAP_CHANNEL_WEIXIN",
        ):
            assert ef_fields[cap_key]["requires_restart"] == "gateway_hint"
        assert ef_fields["DALTON_STATUS_FEEDBACK_ENABLED"]["effective_value"] is True
        assert ef_fields["DALTON_FEISHU_ENABLED"]["effective_value"] is False

        # Discord bot token rejects "Bot " prefix and whitespace
        r_bot_prefix = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 0,
                "values": {"DALTON_DISCORD_BOT_TOKEN": "Bot fake-token-0001"},
            },
        )
        assert r_bot_prefix.status_code == 422
        assert r_bot_prefix.json()["errors"] == [
            {"setting_name": "DALTON_DISCORD_BOT_TOKEN", "reason": "invalid_discord_bot_token"}
        ]
        assert "fake-token-0001" not in r_bot_prefix.text

        # Application ID without Bot Token -> incomplete_credential_group
        r_app_only = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 0,
                "values": {"DALTON_DISCORD_APPLICATION_ID": "123456789012345678"},
            },
        )
        assert r_app_only.status_code == 422
        assert r_app_only.json()["errors"] == [
            {"setting_name": "DALTON_DISCORD_BOT_TOKEN", "reason": "incomplete_credential_group"}
        ]

        # Non-snowflake Application ID -> invalid_discord_application_id
        r_bad_app = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 0,
                "values": {
                    "DALTON_DISCORD_BOT_TOKEN": "discord-raw-token-not-real-0001",
                    "DALTON_DISCORD_APPLICATION_ID": "not-a-snowflake",
                },
            },
        )
        assert r_bad_app.status_code == 422
        assert r_bad_app.json()["errors"] == [
            {
                "setting_name": "DALTON_DISCORD_APPLICATION_ID",
                "reason": "invalid_discord_application_id",
            }
        ]

        # Numeric & WEB_BASE_URL validation bounds
        r_bad_nums = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 0,
                "values": {
                    "FEISHU_SEND_CARD_TIMEOUT_S": "301",
                    "DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS": "5001",
                    "WEB_BASE_URL": "https://user:pass@app.example.com",
                },
            },
        )
        assert r_bad_nums.status_code == 422
        err_map = {e["setting_name"]: e["reason"] for e in r_bad_nums.json()["errors"]}
        assert err_map == {
            "FEISHU_SEND_CARD_TIMEOUT_S": "invalid_number_range",
            "DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS": "invalid_number_range",
            "WEB_BASE_URL": "url_contains_userinfo",
        }

        # Channel capability prerequisites: CHANNEL_FEISHU/DISCORD="true" require gateway + credentials
        r_no_creds = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 0,
                "values": {
                    "DALTON_CAP_CHANNEL_FEISHU": "true",
                    "DALTON_CAP_CHANNEL_DISCORD": "true",
                },
            },
        )
        assert r_no_creds.status_code == 422
        cred_errs = {e["setting_name"]: e["reason"] for e in r_no_creds.json()["errors"]}
        assert cred_errs == {
            "DALTON_CAP_CHANNEL_FEISHU": "channel_credentials_required",
            "DALTON_CAP_CHANNEL_DISCORD": "channel_credentials_required",
        }

        r_no_gw = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 0,
                "values": {
                    "DALTON_CAP_CHANNEL_GATEWAY": "false",
                    "DALTON_CAP_CHANNEL_FEISHU": "true",
                    "DALTON_CAP_CHANNEL_DISCORD": "true",
                },
            },
        )
        assert r_no_gw.status_code == 422
        gw_errs = {e["setting_name"]: e["reason"] for e in r_no_gw.json()["errors"]}
        assert gw_errs == {
            "DALTON_CAP_CHANNEL_FEISHU": "prerequisite_capability_disabled",
            "DALTON_CAP_CHANNEL_DISCORD": "prerequisite_capability_disabled",
        }

        # Valid combined save succeeds and normalizes WEB_BASE_URL
        r_ok = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 0,
                "values": {
                    "DALTON_FEISHU_APP_ID": "cli_batch3_ok",
                    "DALTON_FEISHU_APP_SECRET": FAKE_FEISHU_SECRET,
                    "DALTON_DISCORD_BOT_TOKEN": "discord-raw-token-not-real-0002",
                    "DALTON_DISCORD_APPLICATION_ID": "123456789012345678",
                    "DALTON_CAP_CHANNEL_FEISHU": "true",
                    "DALTON_CAP_CHANNEL_DISCORD": "true",
                    "FEISHU_SEND_CARD_TIMEOUT_S": "25.5",
                    "DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS": "500",
                    "WEB_BASE_URL": "https://app.example.com/",
                },
            },
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["revision"] == 1
        assert fake_db.rows["WEB_BASE_URL"] == "https://app.example.com"
        assert "discord-raw-token-not-real-0002" not in r_ok.text

    def test_discord_bot_probe_verdicts_and_app_id_matching(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import httpx

        monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 3)
        monkeypatch.setenv("DALTON_PROFILE", "everflow")
        key_specs.cache_clear()
        fake_db = _FakeEncryptedStore(
            revision=2,
            rows={
                "DALTON_DISCORD_BOT_TOKEN": "discord-saved-token-not-real-0003",
                "DALTON_DISCORD_APPLICATION_ID": "123456789012345678",
            },
        )
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        client = _make_client()

        # 1. 200 matching Application ID -> valid
        mock_http = self._patch_probe_client(
            monkeypatch,
            response=httpx.Response(200, json={"id": "123456789012345678", "name": "Dalton"}),
        )
        r_ok = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={"target": "discord_bot", "expected_revision": 2},
        )
        assert r_ok.status_code == 200
        assert r_ok.json() == {
            "ok": True,
            "network_reachable": True,
            "credentials_valid": True,
            "verdict": "valid",
            "detail_code": "discord_verified",
        }
        assert mock_http.get.call_args.args[0] == dc_probes.DISCORD_OAUTH_APPLICATION_ME_ENDPOINT
        assert (
            mock_http.get.call_args.kwargs["headers"]["Authorization"]
            == "Bot discord-saved-token-not-real-0003"
        )
        assert "discord-saved-token-not-real-0003" not in r_ok.text

        # 2. 200 mismatched Application ID -> invalid_credentials / discord_app_id_mismatch
        self._patch_probe_client(
            monkeypatch,
            response=httpx.Response(200, json={"id": "999999999999999999"}),
        )
        r_mismatch = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={"target": "discord_bot", "expected_revision": 2},
        )
        assert r_mismatch.status_code == 200
        assert r_mismatch.json()["verdict"] == "invalid_credentials"
        assert r_mismatch.json()["detail_code"] == "discord_app_id_mismatch"

        # 3. 200 without Application ID (cleared in draft) -> valid
        self._patch_probe_client(
            monkeypatch,
            response=httpx.Response(200, json={"id": "999999999999999999"}),
        )
        r_no_app = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "target": "discord_bot",
                "values": {
                    "DALTON_DISCORD_BOT_TOKEN": "discord-draft-token-not-real-0004",
                    "DALTON_DISCORD_APPLICATION_ID": None,
                },
            },
        )
        assert r_no_app.status_code == 200
        assert r_no_app.json()["verdict"] == "valid"

        # 4. 401 -> invalid_credentials / discord_invalid_token
        self._patch_probe_client(monkeypatch, response=httpx.Response(401))
        r_401 = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={"target": "discord_bot", "expected_revision": 2},
        )
        assert r_401.status_code == 200
        assert r_401.json()["verdict"] == "invalid_credentials"
        assert r_401.json()["detail_code"] == "discord_invalid_token"

        # 5. 429 -> rate_limited
        self._patch_probe_client(monkeypatch, response=httpx.Response(429))
        r_429 = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={"target": "discord_bot", "expected_revision": 2},
        )
        assert r_429.status_code == 200
        assert r_429.json()["verdict"] == "rate_limited"

        # 6. Network timeout -> network_error
        self._patch_probe_client(monkeypatch, side_effect=httpx.ConnectTimeout("timeout"))
        r_timeout = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={"target": "discord_bot", "expected_revision": 2},
        )
        assert r_timeout.status_code == 200
        assert r_timeout.json()["verdict"] == "network_error"
        assert r_timeout.json()["detail_code"] == "network_timeout"

        # 7. "Bot " prefix in draft -> format_invalid without outbound request
        mock_unused = self._patch_probe_client(
            monkeypatch, response=httpx.Response(200, json={"id": "123456789012345678"})
        )
        r_prefix = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "target": "discord_bot",
                "values": {"DALTON_DISCORD_BOT_TOKEN": "Bot bad-prefix-token"},
            },
        )
        assert r_prefix.status_code == 200
        assert r_prefix.json()["verdict"] == "format_invalid"
        assert r_prefix.json()["detail_code"] == "invalid_discord_bot_token"
        mock_unused.get.assert_not_awaited()

    def test_internal_runtime_credentials_endpoint_auth_and_payload(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.dalton.app.router import router as dalton_router

        svc_token = "test-service-token-runtime-creds-0123456789"
        monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 3)
        monkeypatch.setenv("DALTON_ENABLED", "1")
        monkeypatch.setenv("DALTON_PROFILE", "everflow")
        monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", svc_token)
        monkeypatch.setenv("PUBLIC_APP_URL", "https://fallback.example.com/")
        monkeypatch.setattr(setup_env, "_at_start", {})
        dc_snapshot.set_active_snapshot(
            dc_snapshot.build_snapshot(
                9,
                {
                    "DALTON_FEISHU_APP_ID": "cli_rt_9",
                    "DALTON_FEISHU_APP_SECRET": FAKE_FEISHU_SECRET,
                    "DALTON_FEISHU_ENABLED": "true",
                    "DALTON_DISCORD_BOT_TOKEN": "discord-rt-tok-not-real-0009",
                    "DALTON_DISCORD_APPLICATION_ID": "123456789012345678",
                    "DALTON_DISCORD_ENABLED": "true",
                    "DALTON_WEIXIN_ENABLED": "true",
                    "DALTON_DISCORD_STATUS_FEEDBACK_ENABLED": "false",
                    "DALTON_COLLEAGUE_DISPATCH_ENABLED": "false",
                },
            )
        )

        app = FastAPI()
        app.include_router(dalton_router)
        rt_url = "/api/v1/dalton/channels/internal/runtime-credentials"

        with TestClient(app) as client:
            # Missing token -> 401
            assert client.post(rt_url, json={}).status_code == 401

            # Query params rejected -> 400
            r_qp = client.post(
                f"{rt_url}?foo=1",
                headers={"X-Service-Token": svc_token},
                json={},
            )
            assert r_qp.status_code == 400
            assert r_qp.headers.get("cache-control") == "no-store"

            # X-User-Id rejected -> 400
            r_uid = client.post(
                rt_url,
                headers={"X-Service-Token": svc_token, "X-User-Id": "u-1"},
                json={},
            )
            assert r_uid.status_code == 400

            # Extra body keys rejected -> 422
            r_extra = client.post(
                rt_url,
                headers={"X-Service-Token": svc_token},
                json={"unexpected": True},
            )
            assert r_extra.status_code == 422

            # Valid call -> 200 with Cache-Control: no-store and PUBLIC_APP_URL fallback
            r_ok = client.post(
                rt_url,
                headers={"X-Service-Token": svc_token},
                json={},
            )
            assert r_ok.status_code == 200
            assert r_ok.headers.get("cache-control") == "no-store"
            assert r_ok.json() == {
                "revision": 9,
                "web_base_url": "https://fallback.example.com",
                "colleague_dispatch_enabled": False,
                "status_feedback": {
                    "enabled": True,
                    "platforms": {
                        "feishu": True,
                        "discord": False,
                        "weixin": True,
                    },
                },
                "feishu": {
                    "enabled": True,
                    "app_id": "cli_rt_9",
                    "app_secret": FAKE_FEISHU_SECRET,
                },
                "discord": {
                    "enabled": True,
                    "bot_token": "discord-rt-tok-not-real-0009",
                    "application_id": "123456789012345678",
                },
                "weixin": {
                    "enabled": True,
                },
            }

            # Disabling CHANNEL_DISCORD hides discord secret and forces discord.enabled=False
            monkeypatch.setenv("DALTON_CAP_CHANNEL_DISCORD", "false")
            r_no_disc = client.post(
                rt_url,
                headers={"X-Service-Token": svc_token},
                json={},
            )
            assert r_no_disc.status_code == 200
            assert r_no_disc.json()["discord"] == {
                "enabled": False,
                "bot_token": "",
                "application_id": "",
            }


class TestBatch4Step4cDeploymentCredentials:
    """Step 4c contract tests: DEFAULT_MAX_BATCH=3 gate, 38 B6 fields + 2 compat aliases,
    secret isolation sets, profile scoping (5 Whisper items CORE-only, transcription cap both),
    store.py validation (egress policy, endpoint-change key guard, embedding, Whisper isolation,
    transcription prereqs), and probes.py (official-only llm_provider, embedding, whisper_asr)
    with zero secret echo/logging."""

    def _patch_probe_client(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        method: str = "get",
        response: Any = None,
        side_effect: Any = None,
    ) -> Any:
        import httpx

        mock_client = create_autospec(httpx.AsyncClient, instance=True)
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = False
        target_fn = getattr(mock_client, method)
        if side_effect is not None:
            target_fn.side_effect = side_effect
        else:
            target_fn.return_value = response
        monkeypatch.setattr(
            dc_probes,
            "create_probe_http_client",
            create_autospec(_ORIG_CREATE_PROBE_HTTP_CLIENT, return_value=mock_client),
        )
        return mock_client

    def _patch_public_dns(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        host_ips: dict[str, list[str]] | None = None,
    ) -> Any:
        import ipaddress
        import socket

        overrides = host_ips or {}

        def _fake_getaddrinfo(
            host: Any,
            port: Any,
            family: int = 0,
            type: int = 0,
            proto: int = 0,
            flags: int = 0,
        ) -> list[Any]:
            _ = (family, type, proto, flags)
            cleaned = str(host).strip("[]")
            if cleaned in overrides:
                ips = overrides[cleaned]
            else:
                try:
                    ips = [str(ipaddress.ip_address(cleaned))]
                except ValueError:
                    ips = ["93.184.216.34"]
            results: list[Any] = []
            for ip in ips:
                af = socket.AF_INET6 if ":" in ip else socket.AF_INET
                sockaddr = (ip, int(port or 443), 0, 0) if af == socket.AF_INET6 else (ip, int(port or 443))
                results.append((af, socket.SOCK_STREAM, 6, "", sockaddr))
            return results

        dns_mock = create_autospec(socket.getaddrinfo, side_effect=_fake_getaddrinfo)
        monkeypatch.setattr(socket, "getaddrinfo", dns_mock)
        return dns_mock

    @staticmethod
    def _enable_core_asr_storage(monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DALTON_ASR_STORAGE_ENDPOINT_URL", "http://minio:9000")
        monkeypatch.setenv("DALTON_ASR_STORAGE_BUCKET_NAME", "asr")
        monkeypatch.setenv("DALTON_ASR_STORAGE_ACCESS_KEY_ID", "minio")
        monkeypatch.setenv("DALTON_ASR_STORAGE_SECRET_ACCESS_KEY", "minio-secret")

    def test_default_max_batch_stays_3_gates_batch4_and_expands_secret_isolation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from src.dalton import settings as dalton_settings

        assert dc_catalog.DEFAULT_MAX_BATCH == 4
        assert dc_catalog.OWNER_FILTER_MIN_BATCH == 1
        monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 3)
        assert len(dc_catalog.BATCH4_FIELD_SPECS) == 14
        all_llm_specs = dc_catalog.iter_all_catalog_llm_field_specs()
        active_llm_specs = dc_catalog.iter_active_llm_field_specs(env_view={})
        assert len(all_llm_specs) == 22
        assert len(active_llm_specs) == 13
        assert len(dc_catalog.BATCH4_LLM_SECRET_ENV_NAMES) == 22
        assert len(dc_catalog.BATCH4_ENV_LOCK_ALIASES) == 2
        b4_spec_names = {s.name for s in dc_catalog.BATCH4_FIELD_SPECS} | {s.name for s in all_llm_specs}
        assert len(b4_spec_names) == 36
        assert "OPENAI_BASE_URL" not in b4_spec_names
        assert "ANTHROPIC_BASE_URL" not in b4_spec_names
        assert "DALTON_EMBEDDING_BASE_URL" not in b4_spec_names
        assert "DALTON_WHISPER_API_BASE_URL" not in b4_spec_names

        # All 25 Batch 4 backend secrets are in both DEPLOYMENT_SECRET_ENV_NAMES
        # and SERVER_ONLY_CREDENTIAL_ENV_NAMES, while FMP_API_KEY remains excluded.
        expected_b4_secrets = (
            *dc_catalog.BATCH4_LLM_SECRET_ENV_NAMES,
            "DALTON_EMBEDDING_API_KEY",
            "DALTON_WHISPER_API_KEY",
            "GOOGLE_API_KEY",
        )
        for name in expected_b4_secrets:
            assert name in dc_catalog.DEPLOYMENT_SECRET_ENV_NAMES, name
            assert name in dalton_settings.SERVER_ONLY_CREDENTIAL_ENV_NAMES, name
            assert dalton_settings.is_server_only_credential_env_name(name), name
        assert "FMP_API_KEY" not in dc_catalog.DEPLOYMENT_SECRET_ENV_NAMES
        assert "FMP_API_KEY" not in dalton_settings.SERVER_ONLY_CREDENTIAL_ENV_NAMES

        # While DEFAULT_MAX_BATCH == 3, GET / PUT / POST /test hide and reject Batch 4.
        monkeypatch.setenv("DALTON_PROFILE", "core")
        key_specs.cache_clear()
        fake_db = _FakeEncryptedStore(revision=0)
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        client = _make_client()

        g = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g.status_code == 200
        names = {f["name"] for f in g.json()["fields"]}
        assert names.isdisjoint(b4_spec_names)

        put_res = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 0,
                "values": {"OPENAI_API_KEY": "sk-gated-secret-0001"},
            },
        )
        assert put_res.status_code == 422
        assert put_res.json()["errors"] == [
            {"setting_name": "_unknown", "reason": "unknown_setting"}
        ]
        assert "sk-gated-secret-0001" not in put_res.text

        for target in ("openai_llm", "embedding", "whisper_asr"):
            probe_res = client.post(
                f"{ENDPOINT}/test",
                headers={"Authorization": "Bearer local-jwt"},
                json={"target": target},
            )
            assert probe_res.status_code == 422
            assert probe_res.json()["errors"] == [
                {"setting_name": "_unknown", "reason": "unknown_setting"}
            ]

    def test_batch4_profile_visibility_and_two_env_lock_aliases(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 4)
        key_specs.cache_clear()
        fake_db = _FakeEncryptedStore(revision=0)
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        client = _make_client()

        whisper_keys = {
            "DALTON_WHISPER_API_KEY",
            "DALTON_WHISPER_MODEL",
            "DALTON_WHISPER_RESPONSE_FORMAT",
            "DALTON_WHISPER_ALLOW_NO_AUTH",
        }
        embedding_keys = {
            "DALTON_EMBEDDING_PROVIDER",
            "DALTON_EMBEDDING_MODEL",
            "DALTON_EMBEDDING_API_MODEL",
            "DALTON_EMBEDDING_API_KEY",
            "DALTON_EMBEDDING_DIMENSIONS",
            "DALTON_EMBEDDING_TASK_TYPE_DOC",
            "DALTON_EMBEDDING_TASK_TYPE_QUERY",
            "DALTON_EMBED_MAX_CONCURRENCY",
        }
        active_llm_keys = {s.name for s in dc_catalog.iter_active_llm_field_specs(env_view={})}
        static_b4_keys = {s.name for s in dc_catalog.BATCH4_FIELD_SPECS}

        # Everflow exposes 13 active LLM + 2 switches + 8 embedding (CONVERSATION_ARCHIVE on) = 23 fields;
        # hides 4 Whisper keys (TRANSCRIPTION off + RESEARCHDATA_BRIDGE on) and 9 zero-model LLM keys.
        monkeypatch.setenv("DALTON_PROFILE", "everflow")
        g_ef = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g_ef.status_code == 200
        ef_fields = {f["name"]: f for f in g_ef.json()["fields"] if f["batch"] == 4}
        assert set(ef_fields.keys()) == (static_b4_keys - whisper_keys) | active_llm_keys
        assert "DALTON_CAP_TRANSCRIPTION" in ef_fields
        assert ef_fields.keys().isdisjoint(whisper_keys)

        # Everflow rejects Whisper write and probe with 422 owner_disabled.
        r_ef_put = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={"expected_revision": 0, "values": {"DALTON_WHISPER_MODEL": "whisper-1"}},
        )
        assert r_ef_put.status_code == 422
        assert r_ef_put.json()["errors"] == [
            {"setting_name": "DALTON_WHISPER_MODEL", "reason": "owner_disabled"}
        ]
        r_ef_probe = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={"target": "whisper_asr"},
        )
        assert r_ef_probe.status_code == 422
        assert r_ef_probe.json()["errors"] == [
            {"setting_name": "DALTON_WHISPER_API_KEY", "reason": "owner_disabled"}
        ]

        # Core with TRANSCRIPTION enabled (and CONVERSATION_ARCHIVE still off) exposes 4 Whisper + 13 active LLM + 2 switches,
        # hiding 8 embedding keys until CONVERSATION_ARCHIVE is enabled.
        self._enable_core_asr_storage(monkeypatch)
        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setattr(
            setup_env,
            "_at_start",
            {
                "GOOGLE_API_KEY": "google-legacy-key-0001",
                "DALTON_TRANSCRIPTION_ENABLED": "true",
            },
        )
        g_core_no_archive = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g_core_no_archive.status_code == 200
        core_no_archive_fields = {
            f["name"]: f for f in g_core_no_archive.json()["fields"] if f["batch"] == 4
        }
        assert set(core_no_archive_fields.keys()) == (static_b4_keys - embedding_keys) | active_llm_keys

        # Enabling CONVERSATION_ARCHIVE exposes all 14 static Batch 4 + 13 active LLM fields = 27 fields.
        fake_db.rows["DALTON_CAP_CONVERSATION_ARCHIVE"] = "true"
        fake_db.updated_at["DALTON_CAP_CONVERSATION_ARCHIVE"] = datetime(
            2026, 11, 26, 12, 0, tzinfo=UTC
        )
        g_core = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g_core.status_code == 200
        core_fields = {f["name"]: f for f in g_core.json()["fields"] if f["batch"] == 4}
        assert set(core_fields.keys()) == static_b4_keys | active_llm_keys
        assert "OPENAI_BASE_URL" not in core_fields
        assert "ANTHROPIC_BASE_URL" not in core_fields
        assert "DALTON_EMBEDDING_BASE_URL" not in core_fields
        assert "DALTON_WHISPER_API_BASE_URL" not in core_fields
        for wk in whisper_keys:
            assert core_fields[wk]["requires_restart"] == "transcription_hint"

        # Both Batch 4 compatibility env-lock aliases lock their corresponding groups/fields as env readonly.
        assert core_fields["GEMINI_API_KEY"]["source"] == "env"
        assert core_fields["GEMINI_API_KEY"]["readonly"] is True
        assert core_fields["GEMINI_API_KEY"]["locked_by_env_key"] == "GOOGLE_API_KEY"
        assert core_fields["DALTON_CAP_TRANSCRIPTION"]["source"] == "env"
        assert core_fields["DALTON_CAP_TRANSCRIPTION"]["readonly"] is True
        assert (
            core_fields["DALTON_CAP_TRANSCRIPTION"]["locked_by_env_key"]
            == "DALTON_TRANSCRIPTION_ENABLED"
        )

        # Attempting PUT on any alias-locked field returns 409 env_locked.
        for key, val in (
            ("GEMINI_API_KEY", "AIza-new-0001"),
            ("DALTON_CAP_TRANSCRIPTION", "false"),
        ):
            r_lock = client.put(
                ENDPOINT,
                headers={"Authorization": "Bearer local-jwt"},
                json={"expected_revision": 0, "values": {key: val}},
            )
            assert r_lock.status_code == 409
            assert r_lock.json()["code"] == "env_locked"
            assert r_lock.json()["setting_name"] == key

        # Attempting PUT on A-class base URL overrides returns 422 unknown_setting.
        for removed_key in (
            "OPENAI_BASE_URL",
            "ANTHROPIC_BASE_URL",
            "DALTON_EMBEDDING_BASE_URL",
            "DALTON_WHISPER_API_BASE_URL",
        ):
            r_removed = client.put(
                ENDPOINT,
                headers={"Authorization": "Bearer local-jwt"},
                json={"expected_revision": 0, "values": {removed_key: "https://proxy.example.com/v1"}},
            )
            assert r_removed.status_code == 422
            assert r_removed.json()["errors"] == [
                {"setting_name": "_unknown", "reason": "unknown_setting"}
            ]

    def test_batch4_store_validation_egress_embedding_whisper_and_transcription_prereqs(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._patch_public_dns(monkeypatch)
        monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 4)
        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.delenv("DALTON_OPERATOR_LLM_ENDPOINTS", raising=False)
        monkeypatch.delenv("DALTON_TRANSCRIPTION_TOKEN", raising=False)
        self._enable_core_asr_storage(monkeypatch)
        monkeypatch.setattr(setup_env, "_at_start", {})
        key_specs.cache_clear()
        fake_db = _FakeEncryptedStore(
            revision=0,
            rows={
                "OPENAI_API_KEY": "sk-saved-openai-not-real-0001",
                "DALTON_CAP_CONVERSATION_ARCHIVE": "true",
                "DALTON_CAP_TRANSCRIPTION": "true",
            },
        )
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        client = _make_client()

        # 1. A-class base URL overrides are rejected via PUT with 422 unknown_setting and zero echo.
        r_bad_url = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 0,
                "values": {
                    "DALTON_EMBEDDING_BASE_URL": "https://user:pass@proxy.example.com/v1",
                    "DALTON_WHISPER_API_BASE_URL": "https://proxy.example.com/v1?secret=1",
                },
            },
        )
        assert r_bad_url.status_code == 422
        assert r_bad_url.json()["errors"] == [
            {"setting_name": "_unknown", "reason": "unknown_setting"},
            {"setting_name": "_unknown", "reason": "unknown_setting"},
        ]
        assert "user:pass" not in r_bad_url.text
        assert "secret=1" not in r_bad_url.text

        # 2. Embedding range/provider/task_type checks.
        r_emb_bad = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 0,
                "values": {
                    "DALTON_EMBEDDING_PROVIDER": "cohere",
                    "DALTON_EMBEDDING_DIMENSIONS": "4001",
                    "DALTON_EMBED_MAX_CONCURRENCY": "17",
                },
            },
        )
        assert r_emb_bad.status_code == 422
        emb_errs = {e["setting_name"]: e["reason"] for e in r_emb_bad.json()["errors"]}
        assert emb_errs == {
            "DALTON_EMBEDDING_PROVIDER": "invalid_embedding_provider",
            "DALTON_EMBEDDING_DIMENSIONS": "invalid_number_range",
            "DALTON_EMBED_MAX_CONCURRENCY": "invalid_number_range",
        }

        r_gem_tt = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 0,
                "values": {
                    "DALTON_EMBEDDING_PROVIDER": "gemini",
                    "DALTON_EMBEDDING_TASK_TYPE_DOC": "BOGUS_TASK",
                },
            },
        )
        assert r_gem_tt.status_code == 422
        assert r_gem_tt.json()["errors"] == [
            {
                "setting_name": "DALTON_EMBEDDING_TASK_TYPE_DOC",
                "reason": "invalid_embedding_task_type",
            }
        ]

        # 3. Whisper isolation: allow_no_auth requires .env base_url; custom .env base_url requires dedicated key.
        monkeypatch.delenv("DALTON_WHISPER_API_BASE_URL", raising=False)
        r_wh_no_url = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 0,
                "values": {"DALTON_WHISPER_ALLOW_NO_AUTH": "true"},
            },
        )
        assert r_wh_no_url.status_code == 422
        assert r_wh_no_url.json()["errors"] == [
            {
                "setting_name": "DALTON_WHISPER_ALLOW_NO_AUTH",
                "reason": "whisper_base_url_required_for_no_auth",
            }
        ]

        monkeypatch.setenv("DALTON_WHISPER_API_BASE_URL", "https://whisper.example.com/v1")
        r_wh_custom_no_key = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 0,
                "values": {"DALTON_WHISPER_MODEL": "whisper-1"},
            },
        )
        assert r_wh_custom_no_key.status_code == 422
        assert r_wh_custom_no_key.json()["errors"] == [
            {
                "setting_name": "DALTON_WHISPER_API_KEY",
                "reason": "whisper_api_key_required_for_custom_endpoint",
            }
        ]

        # 4. Enabling DALTON_CAP_TRANSCRIPTION requires storage + DALTON_TRANSCRIPTION_TOKEN.
        fake_db.rows.pop("DALTON_CAP_TRANSCRIPTION", None)
        monkeypatch.delenv("DALTON_ASR_STORAGE_ENDPOINT_URL", raising=False)
        r_tr_missing = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 0,
                "values": {"DALTON_CAP_TRANSCRIPTION": "true"},
            },
        )
        assert r_tr_missing.status_code == 422
        assert r_tr_missing.json()["errors"] == [
            {
                "setting_name": "DALTON_CAP_TRANSCRIPTION",
                "reason": "transcription_prerequisites_missing",
            }
        ]

        # 5. Once transcription prereqs are set, valid Batch 4 save succeeds without URL keys in DB.
        monkeypatch.setenv("DALTON_TRANSCRIPTION_TOKEN", "tr-tok-0001")
        monkeypatch.setenv("DALTON_ASR_STORAGE_ENDPOINT_URL", "http://minio:9000")
        monkeypatch.setenv("DALTON_ASR_STORAGE_BUCKET_NAME", "asr")
        monkeypatch.setenv("DALTON_ASR_STORAGE_ACCESS_KEY_ID", "minio")
        monkeypatch.setenv("DALTON_ASR_STORAGE_SECRET_ACCESS_KEY", "minio-secret")

        r_ok = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 0,
                "values": {
                    "DEEPSEEK_API_KEY": "sk-ds-secret-not-real-0001",
                    "DALTON_EMBEDDING_PROVIDER": "openai",
                    "DALTON_EMBEDDING_API_KEY": "sk-emb-secret-not-real-0003",
                    "DALTON_EMBEDDING_DIMENSIONS": "1536",
                    "DALTON_EMBED_MAX_CONCURRENCY": "4",
                    "DALTON_WHISPER_API_KEY": "wh-secret-not-real-0002",
                    "DALTON_CAP_TRANSCRIPTION": "true",
                },
            },
        )
        assert r_ok.status_code == 200
        assert r_ok.json()["revision"] == 1
        assert "DALTON_EMBEDDING_BASE_URL" not in fake_db.rows
        assert "DALTON_WHISPER_API_BASE_URL" not in fake_db.rows
        assert "sk-ds-secret-not-real-0001" not in r_ok.text
        assert "wh-secret-not-real-0002" not in r_ok.text
        assert "sk-emb-secret-not-real-0003" not in r_ok.text

    def test_batch4_llm_provider_probes_verdicts_headers_and_egress(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        import httpx

        self._patch_public_dns(monkeypatch)
        monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 4)
        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.delenv("DALTON_OPERATOR_LLM_ENDPOINTS", raising=False)
        monkeypatch.setattr(setup_env, "_at_start", {})
        key_specs.cache_clear()
        fake_db = _FakeEncryptedStore(
            revision=3,
            rows={"DEEPSEEK_API_KEY": "sk-ds-saved-not-real-0003"},
        )
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        client = _make_client()

        # 1. OpenRouter is inactive by default (0 visible models -> 422 owner_disabled);
        #    once a visible OpenRouter model exists in ModelConfig, it probes GET /key with Bearer header.
        r_or_disabled = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "target": "openrouter_llm",
                "values": {"OPENROUTER_API_KEY": "sk-or-draft-not-real-0001"},
            },
        )
        assert r_or_disabled.status_code == 422
        assert r_or_disabled.json()["errors"] == [
            {"setting_name": "OPENROUTER_API_KEY", "reason": "owner_disabled"}
        ]

        from src.llms.llm import LLM, ModelConfig

        base_mc = LLM.get_model_config()
        or_mc = ModelConfig.from_compiled(
            llm_config={
                **base_mc.llm_config,
                "openrouter/test-visible": {"provider": "openrouter", "visible": True},
            },
            manifest=base_mc.manifest,
        )
        monkeypatch.setattr(LLM, "get_model_config", classmethod(lambda cls: or_mc))

        mock_or = self._patch_probe_client(
            monkeypatch, response=httpx.Response(200, json={"data": {"limit": 10}})
        )
        r_or = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "target": "openrouter_llm",
                "values": {"OPENROUTER_API_KEY": "sk-or-draft-not-real-0001"},
            },
        )
        assert r_or.status_code == 200
        assert r_or.json()["verdict"] == "valid"
        assert mock_or.get.call_args.args[0] == "https://openrouter.ai/api/v1/key"
        assert (
            mock_or.get.call_args.kwargs["headers"]["Authorization"]
            == "Bearer sk-or-draft-not-real-0001"
        )
        assert "sk-or-draft-not-real-0001" not in r_or.text

        # 2. Anthropic probes official /v1/models with x-api-key header (ignores any .env base URL).
        monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://ignored-ant-proxy.example.com")
        monkeypatch.setenv("ANTHROPIC_API_URL", "https://ignored-ant-alias.example.com")
        mock_ant = self._patch_probe_client(
            monkeypatch, response=httpx.Response(200, json={"data": []})
        )
        r_ant = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "target": "anthropic_llm",
                "values": {
                    "ANTHROPIC_API_KEY": "sk-ant-draft-not-real-0002",
                },
            },
        )
        assert r_ant.status_code == 200
        assert r_ant.json()["verdict"] == "valid"
        assert mock_ant.get.call_args.args[0].startswith("https://api.anthropic.com/v1/models")
        assert mock_ant.get.call_args.kwargs["headers"]["x-api-key"] == "sk-ant-draft-not-real-0002"

        # 3. Gemini 400 with "API key not valid" classifies as invalid_credentials, never echoes key.
        self._patch_probe_client(
            monkeypatch,
            response=httpx.Response(400, json={"error": {"message": "API key not valid"}}),
        )
        with caplog.at_level("INFO", logger="src.dalton.deployment_credentials.probes"):
            r_gem = client.post(
                f"{ENDPOINT}/test",
                headers={"Authorization": "Bearer local-jwt"},
                json={
                    "target": "gemini_llm",
                    "values": {"GEMINI_API_KEY": "AIza-bad-secret-not-real-0003"},
                },
            )
        assert r_gem.status_code == 200
        assert r_gem.json()["verdict"] == "invalid_credentials"
        assert "AIza-bad-secret-not-real-0003" not in r_gem.text
        assert "AIza-bad-secret-not-real-0003" not in caplog.text

        # 4. Saved DeepSeek key requires expected_revision and uses manifest models_url.
        r_ds_norev = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={"target": "deepseek_llm"},
        )
        assert r_ds_norev.status_code == 409
        assert r_ds_norev.json()["code"] == "revision_conflict"

        mock_ds = self._patch_probe_client(
            monkeypatch, response=httpx.Response(200, json={"data": []})
        )
        r_ds = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={"target": "deepseek_llm", "expected_revision": 3},
        )
        assert r_ds.status_code == 200
        assert r_ds.json()["verdict"] == "valid"
        assert mock_ds.get.call_args.args[0] == "https://api.deepseek.com/models"
        assert "sk-ds-saved-not-real-0003" not in r_ds.text

        # 5. OpenAI probe strictly targets manifest official host and rejects draft OPENAI_BASE_URL.
        monkeypatch.setenv("OPENAI_BASE_URL", "https://ignored-oai-proxy.example.com/v1")
        monkeypatch.setenv("OPENAI_API_BASE", "https://ignored-oai-alias.example.com/v1")
        mock_oai_official = self._patch_probe_client(
            monkeypatch, response=httpx.Response(200, json={"data": []})
        )
        r_oai_official = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "target": "openai_llm",
                "values": {"OPENAI_API_KEY": "sk-oai-draft-not-real-0004"},
            },
        )
        assert r_oai_official.status_code == 200
        assert r_oai_official.json()["verdict"] == "valid"
        assert mock_oai_official.get.call_args.args[0] == "https://api.openai.com/v1/models"

        r_rejected_base = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "target": "openai_llm",
                "values": {
                    "OPENAI_API_KEY": "sk-oai-draft-not-real-0004",
                    "OPENAI_BASE_URL": "https://proxy.example.com/v1",
                },
            },
        )
        assert r_rejected_base.status_code == 422
        assert r_rejected_base.json()["errors"] == [
            {"setting_name": "_unknown", "reason": "unknown_setting"}
        ]

        # 6. 429 and timeout verdicts.
        self._patch_probe_client(monkeypatch, response=httpx.Response(429))
        r_429 = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={"target": "deepseek_llm", "expected_revision": 3},
        )
        assert r_429.status_code == 200
        assert r_429.json()["verdict"] == "rate_limited"

        self._patch_probe_client(monkeypatch, side_effect=httpx.ConnectTimeout("timeout"))
        r_to = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={"target": "deepseek_llm", "expected_revision": 3},
        )
        assert r_to.status_code == 200
        assert r_to.json()["verdict"] == "network_error"
        assert r_to.json()["detail_code"] == "network_timeout"

    def test_batch4_embedding_probe_openai_and_gemini(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import httpx

        self._patch_public_dns(monkeypatch)
        monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 4)
        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.delenv("DALTON_OPERATOR_LLM_ENDPOINTS", raising=False)
        monkeypatch.setattr(setup_env, "_at_start", {})
        key_specs.cache_clear()
        fake_db = _FakeEncryptedStore(
            revision=4,
            rows={
                "DALTON_CAP_CONVERSATION_ARCHIVE": "true",
                "GEMINI_API_KEY": "AIza-saved-embed-not-real-0004",
            },
        )
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        client = _make_client()

        # 1. OpenAI embedding probe succeeds with matching dimensions.
        mock_oai = self._patch_probe_client(
            monkeypatch,
            method="post",
            response=httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1] * 8}]}),
        )
        r_oai = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "target": "embedding",
                "values": {
                    "DALTON_EMBEDDING_PROVIDER": "openai",
                    "DALTON_EMBEDDING_DIMENSIONS": "8",
                    "DALTON_EMBEDDING_API_KEY": "sk-emb-draft-not-real-0001",
                },
            },
        )
        assert r_oai.status_code == 200
        assert r_oai.json() == {
            "ok": True,
            "network_reachable": True,
            "credentials_valid": True,
            "verdict": "valid",
            "detail_code": "embedding_verified",
        }
        assert mock_oai.post.call_args.args[0] == "https://api.openai.com/v1/embeddings"
        assert (
            mock_oai.post.call_args.kwargs["headers"]["Authorization"]
            == "Bearer sk-emb-draft-not-real-0001"
        )
        assert "sk-emb-draft-not-real-0001" not in r_oai.text

        # 2. Dimension mismatch -> format_invalid / embedding_dimension_mismatch.
        self._patch_probe_client(
            monkeypatch,
            method="post",
            response=httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1] * 4}]}),
        )
        r_dim = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "target": "embedding",
                "values": {
                    "DALTON_EMBEDDING_PROVIDER": "openai",
                    "DALTON_EMBEDDING_DIMENSIONS": "8",
                    "DALTON_EMBEDDING_API_KEY": "sk-emb-draft-not-real-0001",
                },
            },
        )
        assert r_dim.status_code == 200
        assert r_dim.json()["verdict"] == "format_invalid"
        assert r_dim.json()["detail_code"] == "embedding_dimension_mismatch"

        # 3. Gemini embedding falls back to saved GEMINI_API_KEY on matching expected_revision.
        mock_gem = self._patch_probe_client(
            monkeypatch,
            method="post",
            response=httpx.Response(200, json={"embedding": {"values": [0.2] * 16}}),
        )
        r_gem = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "target": "embedding",
                "expected_revision": 4,
                "values": {
                    "DALTON_EMBEDDING_PROVIDER": "gemini",
                    "DALTON_EMBEDDING_DIMENSIONS": "16",
                },
            },
        )
        assert r_gem.status_code == 200
        assert r_gem.json()["verdict"] == "valid"
        assert (
            mock_gem.post.call_args.args[0]
            == "https://generativelanguage.googleapis.com/v1beta/models/gemini-embedding-2:embedContent"
        )
        assert (
            mock_gem.post.call_args.kwargs["headers"]["x-goog-api-key"]
            == "AIza-saved-embed-not-real-0004"
        )
        assert "AIza-saved-embed-not-real-0004" not in r_gem.text

    def test_batch4_whisper_asr_probe_key_isolation_and_no_auth(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import httpx

        self._patch_public_dns(monkeypatch)
        self._enable_core_asr_storage(monkeypatch)
        monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 4)
        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.delenv("DALTON_OPERATOR_LLM_ENDPOINTS", raising=False)
        monkeypatch.setattr(setup_env, "_at_start", {})
        key_specs.cache_clear()
        fake_db = _FakeEncryptedStore(
            revision=5,
            rows={
                "DALTON_CAP_TRANSCRIPTION": "true",
                "OPENAI_API_KEY": "sk-saved-openai-whisper-fallback-0005",
            },
        )
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        client = _make_client()

        # 1. Official api.openai.com falls back to saved OPENAI_API_KEY on matching revision.
        mock_oai = self._patch_probe_client(
            monkeypatch, response=httpx.Response(200, json={"data": []})
        )
        r_oai = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={"target": "whisper_asr", "expected_revision": 5},
        )
        assert r_oai.status_code == 200
        assert r_oai.json()["verdict"] == "valid"
        assert mock_oai.get.call_args.args[0] == "https://api.openai.com/v1/models"
        assert (
            mock_oai.get.call_args.kwargs["headers"]["Authorization"]
            == "Bearer sk-saved-openai-whisper-fallback-0005"
        )
        assert "sk-saved-openai-whisper-fallback-0005" not in r_oai.text

        # 2. Drafting A-class DALTON_WHISPER_API_BASE_URL in /test is rejected with 422 unknown_setting.
        r_draft_url = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "target": "whisper_asr",
                "values": {
                    "DALTON_WHISPER_API_BASE_URL": "https://whisper.example.com/v1",
                },
            },
        )
        assert r_draft_url.status_code == 422
        assert r_draft_url.json()["errors"] == [
            {"setting_name": "_unknown", "reason": "unknown_setting"}
        ]

        # 3. Custom .env host NEVER falls back to OPENAI_API_KEY -> format_invalid with zero outbound call.
        monkeypatch.setenv("DALTON_WHISPER_API_BASE_URL", "https://whisper.example.com/v1")
        mock_unused = self._patch_probe_client(
            monkeypatch, response=httpx.Response(200, json={"data": []})
        )
        r_custom_no_key = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={"target": "whisper_asr", "expected_revision": 5},
        )
        assert r_custom_no_key.status_code == 200
        assert r_custom_no_key.json()["verdict"] == "format_invalid"
        assert (
            r_custom_no_key.json()["detail_code"]
            == "whisper_api_key_required_for_custom_endpoint"
        )
        mock_unused.get.assert_not_awaited()

        # 4. allow_no_auth=true + custom .env URL omits Authorization header completely.
        mock_no_auth = self._patch_probe_client(
            monkeypatch, response=httpx.Response(200, json={"data": []})
        )
        r_no_auth = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "target": "whisper_asr",
                "values": {"DALTON_WHISPER_ALLOW_NO_AUTH": True},
            },
        )
        assert r_no_auth.status_code == 200
        assert r_no_auth.json()["verdict"] == "valid"
        assert mock_no_auth.get.call_args.args[0] == "https://whisper.example.com/v1/models"
        assert "Authorization" not in mock_no_auth.get.call_args.kwargs["headers"]

        # 5. Private IP in .env blocked by egress_policy without outbound request.
        monkeypatch.setenv("DALTON_WHISPER_API_BASE_URL", "http://127.0.0.1:9002/v1")
        mock_priv = self._patch_probe_client(
            monkeypatch, response=httpx.Response(200, json={"data": []})
        )
        r_priv = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "target": "whisper_asr",
                "values": {"DALTON_WHISPER_ALLOW_NO_AUTH": True},
            },
        )
        assert r_priv.status_code == 200
        assert r_priv.json()["verdict"] == "format_invalid"
        assert r_priv.json()["detail_code"] == "egress_blocked"
        mock_priv.get.assert_not_awaited()

        # 6. 401 -> invalid_credentials / whisper_invalid_credentials.
        monkeypatch.setenv("DALTON_WHISPER_API_BASE_URL", "https://whisper.example.com/v1")
        self._patch_probe_client(monkeypatch, response=httpx.Response(401))
        r_401 = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "target": "whisper_asr",
                "values": {"DALTON_WHISPER_API_KEY": "wh-bad-key-not-real-0006"},
            },
        )
        assert r_401.status_code == 200
        assert r_401.json()["verdict"] == "invalid_credentials"
        assert r_401.json()["detail_code"] == "whisper_invalid_credentials"
        assert "wh-bad-key-not-real-0006" not in r_401.text

    def test_batch4_two_aliases_unified_across_snapshot_get_and_probes(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Both Batch 4 compatibility aliases normalize identically across snapshot, GET, and probes."""
        import httpx

        self._patch_public_dns(monkeypatch)
        monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 4)
        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.delenv("DALTON_OPERATOR_LLM_ENDPOINTS", raising=False)
        monkeypatch.setattr(
            setup_env,
            "_at_start",
            {
                "GOOGLE_API_KEY": "AIza-google-alias-not-real-0003",
                "DALTON_TRANSCRIPTION_ENABLED": "true",
            },
        )
        key_specs.cache_clear()
        fake_db = _FakeEncryptedStore(revision=0)
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        client = _make_client()

        # 1. Unified snapshot reads normalize both aliases to canonical keys.
        gem_grp = dc_snapshot.get_credential_group("gemini_llm")
        assert gem_grp.source == "env"
        assert gem_grp.ready is True
        assert gem_grp.values["GEMINI_API_KEY"] == "AIza-google-alias-not-real-0003"

        tx_grp = dc_snapshot.get_credential_group("transcription")
        assert tx_grp.source == "env"
        assert tx_grp.ready is True
        assert tx_grp.values["DALTON_CAP_TRANSCRIPTION"] == "true"

        # 2. Admin GET reports source=env, readonly=True, configured=True, and normalized values
        #    (while keeping secret GEMINI_API_KEY redacted).
        g = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g.status_code == 200
        fields = {f["name"]: f for f in g.json()["fields"]}
        assert "OPENAI_BASE_URL" not in fields
        assert "ANTHROPIC_BASE_URL" not in fields

        assert fields["GEMINI_API_KEY"]["source"] == "env"
        assert fields["GEMINI_API_KEY"]["readonly"] is True
        assert fields["GEMINI_API_KEY"]["configured"] is True
        assert fields["GEMINI_API_KEY"]["locked_by_env_key"] == "GOOGLE_API_KEY"
        assert "value" not in fields["GEMINI_API_KEY"]
        assert "AIza-google-alias-not-real-0003" not in g.text

        assert fields["DALTON_CAP_TRANSCRIPTION"]["source"] == "env"
        assert fields["DALTON_CAP_TRANSCRIPTION"]["readonly"] is True
        assert fields["DALTON_CAP_TRANSCRIPTION"]["configured"] is True
        assert fields["DALTON_CAP_TRANSCRIPTION"]["locked_by_env_key"] == "DALTON_TRANSCRIPTION_ENABLED"
        assert fields["DALTON_CAP_TRANSCRIPTION"]["value"] == "true"

        # 3. Probes read the exact same normalized group values.
        mock_gem = self._patch_probe_client(
            monkeypatch, response=httpx.Response(200, json={"models": []})
        )
        r_gem = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={"target": "gemini_llm"},
        )
        assert r_gem.status_code == 200
        assert r_gem.json()["verdict"] == "valid"
        assert (
            mock_gem.get.call_args.kwargs["headers"]["x-goog-api-key"]
            == "AIza-google-alias-not-real-0003"
        )
        assert "AIza-google-alias-not-real-0003" not in r_gem.text

    def test_batch4_probes_refuse_carrying_existing_key_to_changed_endpoint(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Draft endpoint changes never send saved or .env keys to a new URL."""
        import httpx

        self._patch_public_dns(monkeypatch)
        self._enable_core_asr_storage(monkeypatch)
        monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 4)
        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.delenv("DALTON_OPERATOR_LLM_ENDPOINTS", raising=False)
        monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
        monkeypatch.delenv("OPENAI_API_BASE", raising=False)
        key_specs.cache_clear()
        _patch_local_admin(monkeypatch)
        client = _make_client()

        # 1. Drafting A-class DALTON_EMBEDDING_BASE_URL / DALTON_WHISPER_API_BASE_URL is refused (422 unknown_setting).
        monkeypatch.setattr(
            setup_env,
            "_at_start",
            {
                "DALTON_CAP_CONVERSATION_ARCHIVE": "true",
                "DALTON_CAP_TRANSCRIPTION": "true",
                "OPENAI_API_KEY": "sk-prod-env-openai-0001",
            },
        )
        fake_db = _FakeEncryptedStore(revision=1)
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())

        mock_emb_unused = self._patch_probe_client(
            monkeypatch,
            method="post",
            response=httpx.Response(200, json={"data": [{"embedding": [0.1] * 8}]}),
        )
        r_emb_draft_url = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "target": "embedding",
                "values": {
                    "DALTON_EMBEDDING_PROVIDER": "openai",
                    "DALTON_EMBEDDING_BASE_URL": "https://attacker-emb.example.com/v1",
                },
            },
        )
        assert r_emb_draft_url.status_code == 422
        assert r_emb_draft_url.json()["errors"] == [
            {"setting_name": "_unknown", "reason": "unknown_setting"}
        ]
        mock_emb_unused.post.assert_not_awaited()

        r_wh_draft_url = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "target": "whisper_asr",
                "values": {"DALTON_WHISPER_API_BASE_URL": "https://attacker-wh.example.com/v1"},
            },
        )
        assert r_wh_draft_url.status_code == 422
        assert r_wh_draft_url.json()["errors"] == [
            {"setting_name": "_unknown", "reason": "unknown_setting"}
        ]

        # 2. Custom .env DALTON_EMBEDDING_BASE_URL never carries .env OPENAI_API_KEY across hosts.
        monkeypatch.setenv("DALTON_EMBEDDING_BASE_URL", "https://custom-emb.example.com/v1")
        r_emb_env_cross_host = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "target": "embedding",
                "values": {"DALTON_EMBEDDING_PROVIDER": "openai"},
            },
        )
        assert r_emb_env_cross_host.status_code == 200
        assert r_emb_env_cross_host.json()["verdict"] == "format_invalid"
        assert r_emb_env_cross_host.json()["detail_code"] == "api_key_required_on_endpoint_change"
        mock_emb_unused.post.assert_not_awaited()
        monkeypatch.delenv("DALTON_EMBEDDING_BASE_URL", raising=False)

        # 3. Whisper with .env DALTON_WHISPER_API_BASE_URL + explicit draft key succeeds.
        monkeypatch.setenv("DALTON_WHISPER_API_BASE_URL", "https://whisper-b.example.com/v1")
        monkeypatch.setattr(setup_env, "_at_start", {})
        saved_db = _FakeEncryptedStore(
            revision=7,
            rows={
                "DALTON_CAP_CONVERSATION_ARCHIVE": "true",
                "DALTON_CAP_TRANSCRIPTION": "true",
                "DALTON_EMBEDDING_PROVIDER": "openai",
                "DALTON_EMBEDDING_API_KEY": "sk-saved-emb-0005",
                "DALTON_WHISPER_API_KEY": "wh-saved-0006",
            },
        )
        monkeypatch.setattr(dc_store, "get_db_connection", saved_db.make_get_db_connection())

        mock_wh_ok = self._patch_probe_client(
            monkeypatch, response=httpx.Response(200, json={"data": []})
        )
        r_wh_ok = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "target": "whisper_asr",
                "expected_revision": 7,
                "values": {"DALTON_WHISPER_API_KEY": "wh-new-draft-0007"},
            },
        )
        assert r_wh_ok.status_code == 200
        assert r_wh_ok.json()["verdict"] == "valid"
        assert mock_wh_ok.get.call_args.args[0] == "https://whisper-b.example.com/v1/models"
        assert (
            mock_wh_ok.get.call_args.kwargs["headers"]["Authorization"]
            == "Bearer wh-new-draft-0007"
        )
        monkeypatch.delenv("DALTON_WHISPER_API_BASE_URL", raising=False)

        # 4. Official Whisper fallback must not carry proxy-only .env OPENAI_API_KEY to api.openai.com.
        monkeypatch.setenv("OPENAI_BASE_URL", "https://proxy-a.example.com/v1")
        monkeypatch.setattr(
            setup_env,
            "_at_start",
            {
                "DALTON_CAP_TRANSCRIPTION": "true",
                "OPENAI_API_KEY": "sk-proxy-only-not-for-openai-0008",
            },
        )
        proxy_only_db = _FakeEncryptedStore(revision=8)
        monkeypatch.setattr(dc_store, "get_db_connection", proxy_only_db.make_get_db_connection())
        mock_wh_proxy_unused = self._patch_probe_client(
            monkeypatch, response=httpx.Response(200, json={"data": []})
        )
        r_wh_proxy = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={"target": "whisper_asr", "expected_revision": 8},
        )
        assert r_wh_proxy.status_code == 200
        assert r_wh_proxy.json()["detail_code"] == "api_key_required_on_endpoint_change"
        mock_wh_proxy_unused.get.assert_not_awaited()

    def test_batch4_save_endpoint_change_requires_key_and_embedding_probe_precedence(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Verify:
        1. Saving DALTON_EMBEDDING_BASE_URL or DALTON_WHISPER_API_BASE_URL when the effective
           endpoint changes and a key exists requires explicitly submitting a new key or clearing
           it in the same request (422 api_key_required_on_endpoint_change with explanation).
        2. Embedding probe uses resolve_embedding_base_url() precedence (OPENAI_BASE_URL, ignoring
           OPENAI_API_BASE) when both env vars are set to different values.
        3. Save validation reuses alias normalization (GOOGLE_API_KEY -> GEMINI_API_KEY) so Core
           inferred provider matches runtime and rejects Gemini + custom DALTON_EMBEDDING_BASE_URL.
        """
        import httpx

        self._patch_public_dns(monkeypatch)
        self._enable_core_asr_storage(monkeypatch)
        monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 4)
        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.delenv("DALTON_OPERATOR_LLM_ENDPOINTS", raising=False)
        monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
        monkeypatch.delenv("OPENAI_API_BASE", raising=False)
        monkeypatch.setattr(setup_env, "_at_start", {})
        key_specs.cache_clear()
        monkeypatch.setattr(
            setup_apply,
            "refresh",
            create_autospec(_ORIG_SETUP_REFRESH, return_value=True),
        )
        monkeypatch.setattr(
            setup_follow,
            "publish_changed",
            create_autospec(_ORIG_PUBLISH_CHANGED, return_value=None),
        )
        _patch_local_admin(monkeypatch)
        client = _make_client()

        # ── Part 1: A-class URL overrides rejected on PUT; .env custom URL requires dedicated embedding key ──
        oai_only_db = _FakeEncryptedStore(
            revision=11,
            rows={
                "DALTON_CAP_CONVERSATION_ARCHIVE": "true",
                "OPENAI_API_KEY": "sk-oai-official-0011",
            },
        )
        monkeypatch.setattr(dc_store, "get_db_connection", oai_only_db.make_get_db_connection())

        for url_key in ("DALTON_EMBEDDING_BASE_URL", "DALTON_WHISPER_API_BASE_URL"):
            r_url_put = client.put(
                ENDPOINT,
                headers={"Authorization": "Bearer local-jwt"},
                json={
                    "expected_revision": 11,
                    "values": {url_key: "https://custom.example.com/v1"},
                },
            )
            assert r_url_put.status_code == 422
            assert r_url_put.json()["errors"] == [
                {"setting_name": "_unknown", "reason": "unknown_setting"}
            ]

        # With .env DALTON_EMBEDDING_BASE_URL + saved OPENAI_API_KEY and no DALTON_EMBEDDING_API_KEY,
        # saving OpenAI embedding provider without a dedicated DALTON_EMBEDDING_API_KEY -> 422.
        monkeypatch.setenv("DALTON_EMBEDDING_BASE_URL", "https://emb-custom.example.com/v1")
        r_emb_oai_fallback = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 11,
                "values": {"DALTON_EMBEDDING_PROVIDER": "openai"},
            },
        )
        assert r_emb_oai_fallback.status_code == 422
        emb_fb_errs = r_emb_oai_fallback.json()["errors"]
        assert emb_fb_errs[0]["setting_name"] == "DALTON_EMBEDDING_API_KEY"
        assert emb_fb_errs[0]["reason"] == "api_key_required_on_endpoint_change"

        # Providing a dedicated DALTON_EMBEDDING_API_KEY succeeds.
        r_emb_oai_ok = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 11,
                "values": {
                    "DALTON_EMBEDDING_PROVIDER": "openai",
                    "DALTON_EMBEDDING_API_KEY": "sk-emb-dedicated-0012",
                },
            },
        )
        assert r_emb_oai_ok.status_code == 200
        assert oai_only_db.rows["DALTON_EMBEDDING_API_KEY"] == "sk-emb-dedicated-0012"
        monkeypatch.delenv("DALTON_EMBEDDING_BASE_URL", raising=False)

        # ── Part 2: Embedding probe with OPENAI_BASE_URL != OPENAI_API_BASE ──
        monkeypatch.setenv("OPENAI_BASE_URL", "https://proxy-a.example.com/v1")
        monkeypatch.setenv("OPENAI_API_BASE", "https://proxy-b.example.com/v1")
        emb_dual_db = _FakeEncryptedStore(
            revision=12,
            rows={
                "DALTON_CAP_CONVERSATION_ARCHIVE": "true",
                "DALTON_EMBEDDING_PROVIDER": "openai",
                "DALTON_EMBEDDING_API_KEY": "sk-emb-for-proxy-a-0012",
            },
        )
        monkeypatch.setattr(dc_store, "get_db_connection", emb_dual_db.make_get_db_connection())

        # 2a. Direct probe of existing config hits OPENAI_BASE_URL (proxy-a), NEVER OPENAI_API_BASE (proxy-b).
        mock_emb_a = self._patch_probe_client(
            monkeypatch,
            method="post",
            response=httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1] * 1536}]}),
        )
        r_dual_ok = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={"target": "embedding", "expected_revision": 12},
        )
        assert r_dual_ok.status_code == 200
        assert r_dual_ok.json()["verdict"] == "valid"
        assert mock_emb_a.post.call_args.args[0] == "https://proxy-a.example.com/v1/embeddings"
        assert (
            mock_emb_a.post.call_args.kwargs["headers"]["Authorization"]
            == "Bearer sk-emb-for-proxy-a-0012"
        )

        # 2b. Drafting DALTON_EMBEDDING_BASE_URL in /test is rejected with 422 unknown_setting.
        mock_emb_b_unused = self._patch_probe_client(
            monkeypatch,
            method="post",
            response=httpx.Response(200, json={"data": [{"index": 0, "embedding": [0.1] * 1536}]}),
        )
        r_dual_block = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "target": "embedding",
                "expected_revision": 12,
                "values": {"DALTON_EMBEDDING_BASE_URL": "https://proxy-b.example.com/v1"},
            },
        )
        assert r_dual_block.status_code == 422
        assert r_dual_block.json()["errors"] == [
            {"setting_name": "_unknown", "reason": "unknown_setting"}
        ]
        mock_emb_b_unused.post.assert_not_awaited()

        # ── Part 3: Save validation alias GOOGLE_API_KEY -> GEMINI_API_KEY matches runtime inference ──
        monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
        monkeypatch.delenv("OPENAI_API_BASE", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
        monkeypatch.setenv("DALTON_EMBEDDING_BASE_URL", "https://custom-emb.example.com/v1")
        monkeypatch.setattr(
            setup_env,
            "_at_start",
            {"GOOGLE_API_KEY": "AIza-google-only-alias-0013"},
        )
        google_alias_db = _FakeEncryptedStore(
            revision=13,
            rows={"DALTON_CAP_CONVERSATION_ARCHIVE": "true"},
        )
        monkeypatch.setattr(dc_store, "get_db_connection", google_alias_db.make_get_db_connection())

        r_alias_gem = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 13,
                "values": {"DALTON_EMBEDDING_DIMENSIONS": "1536"},
            },
        )
        assert r_alias_gem.status_code == 422
        alias_errs = r_alias_gem.json()["errors"]
        assert alias_errs[0]["setting_name"] == "DALTON_EMBEDDING_PROVIDER"
        assert alias_errs[0]["reason"] == "gemini_custom_embedding_base_url_unsupported"

    @pytest.mark.asyncio
    async def test_batch4_core_probes_enforce_connect_time_pinned_egress_transport(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Core probes use core_http_transport (connect-time DNS validation + IP pinning)
        without a separate pre-check DNS lookup + unpinned reconnect."""
        dns_mock = self._patch_public_dns(
            monkeypatch,
            host_ips={
                "api.openai.com": ["127.0.0.1"],
                "rebind-private.example.com": ["127.0.0.1"],
                "rebind-mixed.example.com": ["93.184.216.34", "10.0.0.5"],
            },
        )
        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.delenv("DALTON_OPERATOR_LLM_ENDPOINTS", raising=False)

        # 1. LLM probe blocked at connect time when official hostname resolves to loopback.
        res_llm = await dc_probes.probe_llm_provider(
            "openai_llm",
            "sk-core-egress-test-0001",
        )
        assert res_llm.verdict == "format_invalid"
        assert res_llm.detail_code == "egress_blocked"
        assert dns_mock.call_count == 1

        # 2. Embedding probe blocked at connect time when hostname resolves to loopback.
        dns_mock.reset_mock()
        res_emb = await dc_probes.probe_embedding(
            profile=dc_catalog.DeploymentProfile.CORE,
            environ={
                "DALTON_EMBEDDING_PROVIDER": "openai",
                "DALTON_EMBEDDING_BASE_URL": "https://rebind-private.example.com/v1",
                "DALTON_EMBEDDING_API_KEY": "sk-core-emb-test-0002",
            },
        )
        assert res_emb.verdict == "format_invalid"
        assert res_emb.detail_code == "egress_blocked"
        assert dns_mock.call_count == 1

        # 3. Whisper probe blocked at connect time on mixed public+private DNS answer.
        dns_mock.reset_mock()
        res_wh = await dc_probes.probe_whisper_asr(
            api_base_url="https://rebind-mixed.example.com/v1",
            api_key="wh-core-egress-test-0003",
        )
        assert res_wh.verdict == "format_invalid"
        assert res_wh.detail_code == "egress_blocked"
        assert dns_mock.call_count == 1

    def test_batch4_embedding_rejects_gemini_custom_base_url_and_locked_dimension_mismatch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Reject Gemini + custom DALTON_EMBEDDING_BASE_URL on both save and probe, and reject
        changing embedding dimensions when dalton_embedding_metadata already locks the index."""
        import httpx

        self._patch_public_dns(monkeypatch)
        monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 4)
        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.delenv("DALTON_OPERATOR_LLM_ENDPOINTS", raising=False)
        monkeypatch.setattr(setup_env, "_at_start", {})
        key_specs.cache_clear()
        monkeypatch.setenv("OPENAI_BASE_URL", "https://oai-proxy.example.com/v1")
        fake_db = _FakeEncryptedStore(
            revision=2,
            rows={
                "DALTON_CAP_CONVERSATION_ARCHIVE": "true",
                "OPENAI_API_KEY": "sk-oai-existing-0001",
            },
        )
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        client = _make_client()

        # 1. Save rejects Gemini + custom .env DALTON_EMBEDDING_BASE_URL and suggests OpenAI-compatible provider.
        monkeypatch.setenv("DALTON_EMBEDDING_BASE_URL", "https://custom-emb.example.com/v1")
        r_save_gem = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 2,
                "values": {"DALTON_EMBEDDING_PROVIDER": "gemini"},
            },
        )
        assert r_save_gem.status_code == 422
        save_errs = r_save_gem.json()["errors"]
        assert save_errs[0]["setting_name"] == "DALTON_EMBEDDING_PROVIDER"
        assert save_errs[0]["reason"] == "gemini_custom_embedding_base_url_unsupported"
        assert "openai" in save_errs[0]["message"].lower()

        # 2. Probe also rejects Gemini + custom .env DALTON_EMBEDDING_BASE_URL with zero outbound HTTP call.
        mock_unused = self._patch_probe_client(
            monkeypatch,
            method="post",
            response=httpx.Response(200, json={"embedding": {"values": [0.1] * 1536}}),
        )
        r_probe_gem = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "target": "embedding",
                "values": {
                    "DALTON_EMBEDDING_PROVIDER": "gemini",
                    "DALTON_EMBEDDING_API_KEY": "AIza-draft-custom-0001",
                },
            },
        )
        assert r_probe_gem.status_code == 200
        assert r_probe_gem.json()["verdict"] == "format_invalid"
        assert r_probe_gem.json()["detail_code"] == "gemini_custom_embedding_base_url_unsupported"
        assert "openai" in r_probe_gem.json()["message"].lower()
        assert "AIza-draft-custom-0001" not in r_probe_gem.text
        mock_unused.post.assert_not_awaited()

        # 3. Positive control: saving Gemini embedding while OPENAI_BASE_URL is set (and
        #    DALTON_EMBEDDING_BASE_URL is unset) is allowed.
        monkeypatch.delenv("DALTON_EMBEDDING_BASE_URL", raising=False)
        monkeypatch.setattr(
            setup_apply,
            "refresh",
            create_autospec(_ORIG_SETUP_REFRESH, return_value=True),
        )
        monkeypatch.setattr(
            setup_follow,
            "publish_changed",
            create_autospec(_ORIG_PUBLISH_CHANGED, return_value=None),
        )
        r_gem_ok = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 2,
                "values": {
                    "DALTON_EMBEDDING_PROVIDER": "gemini",
                    "DALTON_EMBEDDING_DIMENSIONS": "1536",
                },
            },
        )
        assert r_gem_ok.status_code == 200

        # 4. Existing locked vector index (1536-d OpenAI) rejects saving a different dimension (3072).
        locked_db = _FakeEncryptedStore(
            revision=5,
            rows={
                "DALTON_CAP_CONVERSATION_ARCHIVE": "true",
                "DALTON_EMBEDDING_PROVIDER": "openai",
                "DALTON_EMBEDDING_MODEL": "text-embedding-3-small",
                "DALTON_EMBEDDING_DIMENSIONS": "1536",
            },
            embedding_metadata={
                "scope": "conversation_archive",
                "provider": "openai",
                "model_label": "text-embedding-3-small",
                "api_model_name": "text-embedding-3-small",
                "dimensions": 1536,
                "task_type_doc": "RETRIEVAL_DOCUMENT",
                "task_type_query": "RETRIEVAL_QUERY",
            },
        )
        monkeypatch.setattr(dc_store, "get_db_connection", locked_db.make_get_db_connection())

        r_dim_mismatch = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 5,
                "values": {"DALTON_EMBEDDING_DIMENSIONS": "3072"},
            },
        )
        assert r_dim_mismatch.status_code == 422
        dim_errs = r_dim_mismatch.json()["errors"]
        assert dim_errs[0]["setting_name"] == "DALTON_EMBEDDING_DIMENSIONS"
        assert dim_errs[0]["reason"] == "embedding_dimension_mismatch"
        assert "3072" in dim_errs[0]["message"]
        assert "1536" in dim_errs[0]["message"]
        assert locked_db.rows["DALTON_EMBEDDING_DIMENSIONS"] == "1536"

        # 5. Keeping matching dimensions while rotating DALTON_EMBEDDING_API_KEY succeeds.
        r_dim_match = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 5,
                "values": {
                    "DALTON_EMBEDDING_DIMENSIONS": "1536",
                    "DALTON_EMBEDDING_API_KEY": "sk-emb-rotated-0009",
                },
            },
        )
        assert r_dim_match.status_code == 200
        assert locked_db.rows["DALTON_EMBEDDING_API_KEY"] == "sk-emb-rotated-0009"


class TestStep4cPrimeOwnerGating:
    """Step 4c': owner declarations, single-request enable-and-fill, runtime pause, and dynamic LLM derivation."""

    def test_single_request_enable_and_fill_and_owner_disabled_422(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 4)
        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.setenv("CHANNEL_GATEWAY_URL", "https://gw.example.com")
        monkeypatch.setenv("DALTON_TRANSCRIPTION_TOKEN", "tr-token-0001")
        monkeypatch.setenv("DALTON_ASR_STORAGE_ENDPOINT_URL", "http://minio:9000")
        monkeypatch.setenv("DALTON_ASR_STORAGE_BUCKET_NAME", "asr")
        monkeypatch.setenv("DALTON_ASR_STORAGE_ACCESS_KEY_ID", "minio")
        monkeypatch.setenv("DALTON_ASR_STORAGE_SECRET_ACCESS_KEY", "minio-secret")
        monkeypatch.setattr(setup_env, "_at_start", {})
        key_specs.cache_clear()
        monkeypatch.setattr(
            setup_apply,
            "refresh",
            create_autospec(_ORIG_SETUP_REFRESH, return_value=True),
        )
        monkeypatch.setattr(
            setup_follow,
            "publish_changed",
            create_autospec(_ORIG_PUBLISH_CHANGED, return_value=None),
        )
        fake_db = _FakeEncryptedStore(revision=0)
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        client = _make_client()

        # 1. Core default hides Batch 4 disabled embedding & whisper credentials;
        #    Batch 3 channel keys stay Everflow-only until Step 4d frontend wiring.
        g0 = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g0.status_code == 200
        by_name0 = {f["name"]: f for f in g0.json()["fields"]}
        assert "DALTON_CAP_CONVERSATION_ARCHIVE" in by_name0
        assert by_name0["DALTON_CAP_CONVERSATION_ARCHIVE"]["owner"] == {"kind": "platform"}
        assert by_name0["DALTON_CAP_CONVERSATION_ARCHIVE"]["owner_enabled"] is True
        assert "DALTON_EMBEDDING_API_KEY" not in by_name0
        assert "DALTON_WHISPER_API_KEY" not in by_name0
        assert "DALTON_CAP_CHANNEL_GATEWAY" not in by_name0
        assert "DALTON_DISCORD_BOT_TOKEN" not in by_name0

        # 2. Submitting Batch 4 fields whose owner remains disabled returns 422 owner_disabled.
        r_disabled = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 0,
                "values": {
                    "DALTON_EMBEDDING_API_KEY": "sk-emb-blocked-0001",
                    "DALTON_WHISPER_API_KEY": "wh-blocked-0001",
                },
            },
        )
        assert r_disabled.status_code == 422
        assert {e["setting_name"]: e["reason"] for e in r_disabled.json()["errors"]} == {
            "DALTON_EMBEDDING_API_KEY": "owner_disabled",
            "DALTON_WHISPER_API_KEY": "owner_disabled",
        }
        assert "sk-emb-blocked-0001" not in r_disabled.text
        assert "wh-blocked-0001" not in r_disabled.text

        # 3. Single PUT request enables Batch 4 switches AND fills subordinate credentials atomically.
        r_enable = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 0,
                "values": {
                    "DALTON_CAP_CONVERSATION_ARCHIVE": "true",
                    "DALTON_EMBEDDING_API_KEY": "sk-emb-enabled-0001",
                    "DALTON_CAP_TRANSCRIPTION": "true",
                    "DALTON_WHISPER_API_KEY": "wh-enabled-0001",
                },
            },
        )
        assert r_enable.status_code == 200
        assert r_enable.json()["revision"] == 1
        assert fake_db.rows["DALTON_EMBEDDING_API_KEY"] == "sk-emb-enabled-0001"
        assert fake_db.rows["DALTON_WHISPER_API_KEY"] == "wh-enabled-0001"

        # 4. GET now shows those subordinate Batch 4 fields with serialized CapabilityOwner metadata.
        g1 = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g1.status_code == 200
        by_name1 = {f["name"]: f for f in g1.json()["fields"]}
        assert by_name1["DALTON_EMBEDDING_API_KEY"]["owner"] == {
            "kind": "capability",
            "capabilities": ["conversation_archive"],
        }
        assert by_name1["DALTON_EMBEDDING_API_KEY"]["owner_enabled"] is True
        assert by_name1["DALTON_WHISPER_API_KEY"]["owner"] == {
            "kind": "capability",
            "capabilities": ["transcription"],
            "predicate": "whisper_worker",
        }
        assert by_name1["DALTON_WHISPER_API_KEY"]["owner_enabled"] is True

    def test_disabling_capability_retains_db_row_pauses_runtime_export_and_keeps_redaction(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 4)
        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.setattr(setup_env, "_at_start", {})
        key_specs.cache_clear()
        monkeypatch.setattr(
            setup_apply,
            "refresh",
            create_autospec(_ORIG_SETUP_REFRESH, return_value=True),
        )
        monkeypatch.setattr(
            setup_follow,
            "publish_changed",
            create_autospec(_ORIG_PUBLISH_CHANGED, return_value=None),
        )
        emb_secret = "sk-emb-retained-secret-0009"
        fake_db = _FakeEncryptedStore(
            revision=2,
            rows={
                "DALTON_CAP_CONVERSATION_ARCHIVE": "true",
                "DALTON_EMBEDDING_API_KEY": emb_secret,
            },
        )
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        client = _make_client()

        # While capability is ON: effective_values exports DALTON_EMBEDDING_API_KEY.
        eff_on = setup_env.effective_values(fake_db.rows)
        assert eff_on["DALTON_EMBEDDING_API_KEY"] == emb_secret

        # Turn capability OFF: saved DB row is preserved, GET hides it, effective_values pauses export.
        r_off = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 2,
                "values": {"DALTON_CAP_CONVERSATION_ARCHIVE": "false"},
            },
        )
        assert r_off.status_code == 200
        assert fake_db.rows["DALTON_EMBEDDING_API_KEY"] == emb_secret

        g_off = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g_off.status_code == 200
        assert "DALTON_EMBEDDING_API_KEY" not in {f["name"] for f in g_off.json()["fields"]}

        eff_off = setup_env.effective_values(fake_db.rows)
        assert eff_off["DALTON_EMBEDDING_API_KEY"] is None

        # Redaction & server-only sandbox isolation still cover the secret even while paused.
        dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(3, fake_db.rows))
        assert ("DALTON_EMBEDDING_API_KEY", emb_secret) in dc_snapshot.active_deployment_secret_values()
        assert "DALTON_EMBEDDING_API_KEY" in dc_catalog.DEPLOYMENT_SECRET_ENV_NAMES
        assert dalton_settings.is_server_only_credential_env_name("DALTON_EMBEDDING_API_KEY")

        # Turn capability back ON: runtime export resumes from the preserved DB row.
        r_on = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 3,
                "values": {"DALTON_CAP_CONVERSATION_ARCHIVE": "true"},
            },
        )
        assert r_on.status_code == 200
        assert setup_env.effective_values(fake_db.rows)["DALTON_EMBEDDING_API_KEY"] == emb_secret

    def test_dynamic_llm_derivation_disabled_providers_and_everflow_whisper_override(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 4)
        monkeypatch.setenv("DALTON_PROFILE", "everflow")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.setattr(setup_env, "_at_start", {})
        key_specs.cache_clear()
        monkeypatch.setattr(
            setup_apply,
            "refresh",
            create_autospec(_ORIG_SETUP_REFRESH, return_value=True),
        )
        monkeypatch.setattr(
            setup_follow,
            "publish_changed",
            create_autospec(_ORIG_PUBLISH_CHANGED, return_value=None),
        )
        ds_secret = "sk-deepseek-dynamic-0007"
        fake_db = _FakeEncryptedStore(
            revision=1,
            rows={
                "DALTON_DISABLED_PROVIDERS": "deepseek",
                "DEEPSEEK_API_KEY": ds_secret,
            },
        )
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        client = _make_client()

        # 1. Disabled LLM provider is hidden from GET, paused in effective_values, and rejected with 422 owner_disabled.
        g_dis = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g_dis.status_code == 200
        dis_names = {f["name"] for f in g_dis.json()["fields"]}
        assert "DEEPSEEK_API_KEY" not in dis_names
        assert "OPENROUTER_API_KEY" not in dis_names
        assert setup_env.effective_values(fake_db.rows)["DEEPSEEK_API_KEY"] is None

        r_dis_put = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={"expected_revision": 1, "values": {"DEEPSEEK_API_KEY": "sk-ds-new-0002"}},
        )
        assert r_dis_put.status_code == 422
        assert r_dis_put.json()["errors"] == [
            {"setting_name": "DEEPSEEK_API_KEY", "reason": "owner_disabled"}
        ]

        # 2. Removing deepseek from DALTON_DISABLED_PROVIDERS and updating DEEPSEEK_API_KEY in one PUT succeeds.
        r_re_enable = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 1,
                "values": {
                    "DALTON_DISABLED_PROVIDERS": None,
                    "DEEPSEEK_API_KEY": "sk-ds-reenabled-0003",
                },
            },
        )
        assert r_re_enable.status_code == 200
        assert fake_db.rows["DEEPSEEK_API_KEY"] == "sk-ds-reenabled-0003"
        assert setup_env.effective_values(fake_db.rows)["DEEPSEEK_API_KEY"] == "sk-ds-reenabled-0003"

        # 3. Shared owner logic across profiles: Everflow exposes Whisper when TRANSCRIPTION + whisper mode are enabled.
        monkeypatch.setenv("DALTON_ASR_WORKER_MODE", "whisper")
        monkeypatch.setenv("DALTON_TRANSCRIPTION_TOKEN", "tr-token-ef-0001")
        monkeypatch.setenv("DALTON_ASR_STORAGE_ENDPOINT_URL", "http://minio:9000")
        monkeypatch.setenv("DALTON_ASR_STORAGE_BUCKET_NAME", "asr")
        monkeypatch.setenv("DALTON_ASR_STORAGE_ACCESS_KEY_ID", "minio")
        monkeypatch.setenv("DALTON_ASR_STORAGE_SECRET_ACCESS_KEY", "minio-secret")
        r_ef_tr = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 2,
                "values": {"DALTON_CAP_TRANSCRIPTION": "true"},
            },
        )
        assert r_ef_tr.status_code == 200
        g_ef_wh = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g_ef_wh.status_code == 200
        ef_wh_names = {f["name"] for f in g_ef_wh.json()["fields"]}
        assert "DALTON_WHISPER_API_KEY" in ef_wh_names
        assert "DALTON_WHISPER_MODEL" in ef_wh_names

    def test_batch1_to_3_owner_filtering_enabled_discord_disable_hides_pauses_and_reenables(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Step 4d enables Batch 1–3 owner filtering: disabling Discord hides fields & pauses export while retaining DB rows."""
        assert dc_catalog.DEFAULT_MAX_BATCH == 4
        assert dc_catalog.OWNER_FILTER_MIN_BATCH == 1
        monkeypatch.setenv("DALTON_PROFILE", "everflow")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.setattr(setup_env, "_at_start", {})
        key_specs.cache_clear()
        monkeypatch.setattr(
            setup_apply,
            "refresh",
            create_autospec(_ORIG_SETUP_REFRESH, return_value=True),
        )
        monkeypatch.setattr(
            setup_follow,
            "publish_changed",
            create_autospec(_ORIG_PUBLISH_CHANGED, return_value=None),
        )
        discord_token = "disc-bot-token-not-real-0001"
        fake_db = _FakeEncryptedStore(
            revision=1,
            rows={
                "DALTON_DISCORD_BOT_TOKEN": discord_token,
                "DALTON_DISCORD_APPLICATION_ID": "123456789012345678",
            },
        )
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        client = _make_client()

        # Turn off Discord capability switch and apply runtime env export (as refresh() does).
        r_off = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 1,
                "values": {"DALTON_CAP_CHANNEL_DISCORD": "false"},
            },
        )
        assert r_off.status_code == 200
        assert fake_db.rows["DALTON_DISCORD_BOT_TOKEN"] == discord_token
        setup_env.export(fake_db.rows)

        # GET omits Discord subordinate fields while disabled, and runtime export pauses the token.
        g_off = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g_off.status_code == 200
        by_name_off = {f["name"]: f for f in g_off.json()["fields"]}
        assert "DALTON_CAP_CHANNEL_DISCORD" in by_name_off
        assert by_name_off["DALTON_CAP_CHANNEL_DISCORD"]["effective_value"] is False
        assert "DALTON_DISCORD_BOT_TOKEN" not in by_name_off
        assert "DALTON_DISCORD_APPLICATION_ID" not in by_name_off
        assert "DALTON_DISCORD_ENABLED" not in by_name_off
        assert setup_env.effective_values(fake_db.rows)["DALTON_DISCORD_BOT_TOKEN"] is None

        # Updating a Discord field while capability stays off returns 422 owner_disabled.
        r_blocked = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 2,
                "values": {"DALTON_DISCORD_APPLICATION_ID": "999888777666555444"},
            },
        )
        assert r_blocked.status_code == 422
        assert r_blocked.json()["errors"] == [
            {"setting_name": "DALTON_DISCORD_APPLICATION_ID", "reason": "owner_disabled"}
        ]

        # Admin can turn Discord back on and update its fields atomically in one PUT.
        r_on = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 2,
                "values": {
                    "DALTON_CAP_CHANNEL_DISCORD": "true",
                    "DALTON_DISCORD_APPLICATION_ID": "999888777666555444",
                },
            },
        )
        assert r_on.status_code == 200
        setup_env.export(fake_db.rows)
        assert setup_env.effective_values(fake_db.rows)["DALTON_DISCORD_BOT_TOKEN"] == discord_token
        g_on = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g_on.status_code == 200
        by_name_on = {f["name"]: f for f in g_on.json()["fields"]}
        assert by_name_on["DALTON_CAP_CHANNEL_DISCORD"]["effective_value"] is True
        assert by_name_on["DALTON_DISCORD_BOT_TOKEN"]["owner_enabled"] is True
        assert by_name_on["DALTON_DISCORD_APPLICATION_ID"]["value"] == "999888777666555444"

    def test_redaction_and_sandbox_share_static_secret_set_without_model_config_or_db(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Redaction and sandbox name rejection use the shared static secret set with zero LLM/DB calls."""
        from src.llms.llm import LLM

        def _forbid_get_model_config(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("redaction/sandbox must not call LLM.get_model_config()")

        monkeypatch.setattr(LLM, "get_model_config", _forbid_get_model_config)
        ds_val = "sk-deepseek-no-db-redact-0001"
        custom_val = "sk-custom-vendor-refresh-0002"
        monkeypatch.setenv("DEEPSEEK_API_KEY", ds_val)
        monkeypatch.setenv("CUSTOM_VENDOR_API_KEY", custom_val)
        monkeypatch.setattr(setup_env, "_at_start", {})
        dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(1, {}))

        try:
            # Startup static set covers catalog LLM keys for both redaction and sandbox rejection without calling LLM.get_model_config().
            assert ("DEEPSEEK_API_KEY", ds_val) in dc_snapshot.active_deployment_secret_values()
            assert dc_snapshot.redact_deployment_secrets(f"leak={ds_val}") == "leak=[REDACTED:DEEPSEEK_API_KEY]"
            assert ds_val in dalton_settings.managed_secret_token_values()
            assert dalton_settings.is_server_only_credential_env_name("DEEPSEEK_API_KEY") is True
            assert dalton_settings.is_server_only_credential_env_name("CUSTOM_VENDOR_API_KEY") is False

            # Refreshing the compiled catalog updates both redaction and sandbox rejection in lockstep.
            dalton_settings.refresh_catalog_llm_secret_env_names(
                {
                    "custom-vendor": {
                        "access_type": "api_key",
                        "env_key": "CUSTOM_VENDOR_API_KEY",
                    }
                }
            )
            assert dalton_settings.is_server_only_credential_env_name("CUSTOM_VENDOR_API_KEY") is True
            assert "CUSTOM_VENDOR_API_KEY" in dalton_settings.SERVER_ONLY_CREDENTIAL_ENV_NAMES
            assert "CUSTOM_VENDOR_API_KEY" in dc_catalog.all_catalog_llm_secret_env_names()
            assert (
                dc_snapshot.redact_deployment_secrets(f"custom={custom_val}")
                == "custom=[REDACTED:CUSTOM_VENDOR_API_KEY]"
            )
            assert custom_val in dalton_settings.managed_secret_token_values()
        finally:
            dalton_settings.reset_catalog_llm_secret_env_names_for_test()

    def test_disabling_gemini_pauses_google_api_key_compat_alias_and_restores_on_reenable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Disabling Gemini pauses GOOGLE_API_KEY export while retaining _at_start for group read, redaction, and re-enable."""
        import os

        monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 4)
        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.delenv("TAVILY_API_KEY", raising=False)
        key_specs.cache_clear()

        legacy_google_key = "AIza-compat-google-alias-0001"
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        monkeypatch.setenv("GOOGLE_API_KEY", legacy_google_key)
        monkeypatch.setattr(setup_env, "_at_start", {"GOOGLE_API_KEY": legacy_google_key})
        dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(1, {}))

        # 1. Disable gemini: effective_values & os.environ pause GOOGLE_API_KEY, _at_start stays intact.
        disabled_rows = {"DALTON_DISABLED_PROVIDERS": "gemini"}
        eff_disabled = setup_env.effective_values(disabled_rows)
        assert eff_disabled.get("GEMINI_API_KEY") is None
        assert eff_disabled.get("GOOGLE_API_KEY") is None
        setup_env.export(disabled_rows)
        assert os.environ.get("GOOGLE_API_KEY") is None
        assert setup_env._at_start["GOOGLE_API_KEY"] == legacy_google_key

        # Credential group read and secret redaction still see GOOGLE_API_KEY via startup snapshot.
        gem_group = dc_snapshot.get_credential_group("gemini_llm")
        assert gem_group.source == "env"
        assert gem_group.ready is True
        assert gem_group.values["GEMINI_API_KEY"] == legacy_google_key
        assert ("GOOGLE_API_KEY", legacy_google_key) in dc_snapshot.active_deployment_secret_values()
        assert (
            dc_snapshot.redact_deployment_secrets(f"key={legacy_google_key}")
            == "key=[REDACTED:GOOGLE_API_KEY]"
        )

        # 2. Re-enable gemini: export restores GOOGLE_API_KEY from _at_start into os.environ.
        eff_reenabled = setup_env.effective_values({})
        assert eff_reenabled.get("GOOGLE_API_KEY") == legacy_google_key
        setup_env.export({})
        assert os.environ.get("GOOGLE_API_KEY") == legacy_google_key

    def test_batch3_get_put_and_export_do_not_call_get_model_config(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When rolled back to Batch 3, GET / PUT / export never call LLM.get_model_config or touch the model catalog."""
        from src.dalton.database import team_model_catalog as tmc_db
        from src.dalton.deployment_credentials import router as dc_router
        from src.llms.llm import LLM

        assert dc_catalog.DEFAULT_MAX_BATCH == 4
        monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 3)
        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.delenv("TAVILY_API_KEY", raising=False)
        key_specs.cache_clear()

        def _forbid(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("Batch 3 request/export path must not touch LLM.get_model_config()")

        monkeypatch.setattr(LLM, "get_model_config", _forbid)
        monkeypatch.setattr(dc_catalog, "get_in_memory_model_config", _forbid)
        monkeypatch.setattr(tmc_db, "get_catalog_head_sync", _forbid)

        fake_db = _FakeEncryptedStore(revision=1, rows={"TAVILY_API_KEY": "tvly-batch3-no-mc-0001"})
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        monkeypatch.setattr(setup_env, "_at_start", {})

        async def _no_counts() -> dict[str, int]:
            return {"daytona": 0, "e2b": 0}

        monkeypatch.setattr(dc_router, "read_existing_cloud_computer_counts", _no_counts)
        monkeypatch.setattr(
            setup_apply,
            "refresh",
            create_autospec(_ORIG_SETUP_REFRESH, return_value=True),
        )
        monkeypatch.setattr(
            setup_follow,
            "publish_changed",
            create_autospec(_ORIG_PUBLISH_CHANGED, return_value=None),
        )

        client = _make_client()

        # 1. GET succeeds without touching model catalog.
        r_get = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert r_get.status_code == 200
        assert any(f["name"] == "TAVILY_API_KEY" for f in r_get.json()["fields"])

        # 2. PUT succeeds without touching model catalog.
        r_put = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 1,
                "values": {"TAVILY_API_KEY": "tvly-batch3-no-mc-0002"},
            },
        )
        assert r_put.status_code == 200
        assert r_put.json()["revision"] == 2

        # 3. Runtime effective_values() and export() succeed without touching model catalog.
        eff = setup_env.effective_values(fake_db.rows)
        assert eff.get("TAVILY_API_KEY") == "tvly-batch3-no-mc-0002"
        setup_env.export(fake_db.rows)

        # 4. Probing a Batch 4 LLM target in Batch 3 rejects with 422 without touching model catalog.
        r_probe = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={"target": "openai_llm", "values": {"OPENAI_API_KEY": "sk-test-0001"}},
        )
        assert r_probe.status_code == 422

    def test_batch4_uses_in_memory_cached_catalog_without_db_and_updates_on_refresh(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Batch 4 derives and caches LLM specs from the in-memory catalog with zero DB I/O and refreshes on catalog update."""
        import copy
        import psycopg

        from src.dalton.database import team_model_catalog as tmc_db
        from src.dalton.deployment_credentials import router as dc_router
        from src.dalton.services.team_model_catalog import compiled as tmc_compiled
        from src.llms.llm import ModelConfig

        monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 4)
        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.delenv("TAVILY_API_KEY", raising=False)
        key_specs.cache_clear()

        def _forbid_db(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("Batch 4 request/export path must not open a DB connection or query catalog")

        monkeypatch.setattr(tmc_db, "get_catalog_head_sync", _forbid_db)
        monkeypatch.setattr(tmc_db, "get_catalog_row_sync", _forbid_db)
        monkeypatch.setattr(psycopg, "connect", _forbid_db)

        fake_db = _FakeEncryptedStore(revision=1, rows={})
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        monkeypatch.setattr(setup_env, "_at_start", {})

        async def _no_counts() -> dict[str, int]:
            return {"daytona": 0, "e2b": 0}

        monkeypatch.setattr(dc_router, "read_existing_cloud_computer_counts", _no_counts)
        monkeypatch.setattr(
            setup_apply,
            "refresh",
            create_autospec(_ORIG_SETUP_REFRESH, return_value=True),
        )
        monkeypatch.setattr(
            setup_follow,
            "publish_changed",
            create_autospec(_ORIG_PUBLISH_CHANGED, return_value=None),
        )

        client = _make_client()

        try:
            tmc_compiled.reset_catalog_caches_for_tests()
            dc_catalog.invalidate_catalog_llm_specs_cache()

            # 1. GET, PUT, effective_values all succeed with zero DB connections/queries and reuse cached tuple.
            r_get = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
            assert r_get.status_code == 200
            specs_a = dc_catalog.iter_all_catalog_llm_field_specs()
            specs_b = dc_catalog.iter_all_catalog_llm_field_specs()
            assert specs_a is specs_b

            r_put = client.put(
                ENDPOINT,
                headers={"Authorization": "Bearer local-jwt"},
                json={
                    "expected_revision": 1,
                    "values": {"OPENAI_API_KEY": "sk-openai-cached-no-db-0001"},
                },
            )
            assert r_put.status_code == 200
            eff = setup_env.effective_values(fake_db.rows)
            assert eff.get("OPENAI_API_KEY") == "sk-openai-cached-no-db-0001"

            # 2. Refreshing the in-memory compiled catalog updates cached LLM field specs immediately.
            base_compiled = tmc_compiled.get_compiled_catalog_sync(allow_db=False)
            new_manifest = copy.deepcopy(base_compiled.model_config.manifest)
            new_manifest.setdefault("provider_config", {})["acme_llm"] = {
                "display_name": "Acme LLM",
                "sdk": "openai",
                "access_type": "api_key",
                "env_key": "ACME_LLM_API_KEY",
                "base_url": "https://api.acme-llm.example.com/v1",
            }
            new_llm_config = {
                **base_compiled.model_config.llm_config,
                "acme-model-1": {"provider": "acme_llm", "visible": True},
            }
            refreshed_mc = ModelConfig.from_compiled(
                llm_config=new_llm_config,
                manifest=new_manifest,
                overlay_stamp=f"{base_compiled.overlay_stamp}|rev:99",
                catalog_revision=99,
            )
            refreshed_compiled = tmc_compiled.CompiledCatalog(
                revision=99,
                payload_sha256="test-refresh-sha",
                overlay_stamp=base_compiled.overlay_stamp,
                oauth_sync_enabled=base_compiled.oauth_sync_enabled,
                legacy_sync_import_status=base_compiled.legacy_sync_import_status,
                legacy_retired_fingerprint=base_compiled.legacy_retired_fingerprint,
                model_config=refreshed_mc,
                dalton_meta=base_compiled.dalton_meta,
                notional_price_index=base_compiled.notional_price_index,
                task_costs=base_compiled.task_costs,
                antigravity_series=base_compiled.antigravity_series,
                provider_variants=base_compiled.provider_variants,
                variant_bound_urls=base_compiled.variant_bound_urls,
                factory_retired_keys=base_compiled.factory_retired_keys,
                readonly_legacy_retired_keys=base_compiled.readonly_legacy_retired_keys,
                team_retired_keys=base_compiled.team_retired_keys,
                curated_setup=base_compiled.curated_setup,
                payload=base_compiled.payload,
                factory_model_keys=base_compiled.factory_model_keys,
                from_db=True,
            )
            tmc_compiled.cache_compiled_catalog(refreshed_compiled)

            refreshed_specs = dc_catalog.iter_all_catalog_llm_field_specs()
            assert refreshed_specs is not specs_a
            assert any(s.name == "ACME_LLM_API_KEY" for s in refreshed_specs)

            r_get_refreshed = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
            assert r_get_refreshed.status_code == 200
            assert any(f["name"] == "ACME_LLM_API_KEY" for f in r_get_refreshed.json()["fields"])
        finally:
            tmc_compiled.reset_catalog_caches_for_tests()
            dc_catalog.invalidate_catalog_llm_specs_cache()

    def test_disabling_colleague_sharing_alone_while_dispatch_enabled_returns_422(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Batch 2 write contract: turning off COLLEAGUE_SHARING alone while dispatch is active returns 422."""
        assert dc_catalog.DEFAULT_MAX_BATCH == 4
        monkeypatch.setenv("DALTON_PROFILE", "everflow")
        key_specs.cache_clear()

        fake_db = _FakeEncryptedStore(
            revision=1,
            rows={"DALTON_COLLEAGUE_DISPATCH_ENABLED": "true"},
        )
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        monkeypatch.setattr(setup_env, "_at_start", {})

        monkeypatch.setattr(
            setup_apply,
            "refresh",
            create_autospec(_ORIG_SETUP_REFRESH, return_value=True),
        )
        monkeypatch.setattr(
            setup_follow,
            "publish_changed",
            create_autospec(_ORIG_PUBLISH_CHANGED, return_value=None),
        )

        client = _make_client()

        # 1. Disabling COLLEAGUE_SHARING alone while colleague dispatch is active -> 422.
        r_bad = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 1,
                "values": {"DALTON_CAP_COLLEAGUE_SHARING": "false"},
            },
        )
        assert r_bad.status_code == 422
        assert r_bad.json()["errors"] == [
            {
                "setting_name": "DALTON_COLLEAGUE_DISPATCH_ENABLED",
                "reason": "prerequisite_capability_disabled",
            }
        ]
        assert fake_db.revision == 1
        assert "DALTON_CAP_COLLEAGUE_SHARING" not in fake_db.rows

        # 2. Disabling both COLLEAGUE_SHARING and colleague dispatch together -> 200.
        r_ok = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 1,
                "values": {
                    "DALTON_CAP_COLLEAGUE_SHARING": "false",
                    "DALTON_COLLEAGUE_DISPATCH_ENABLED": "false",
                },
            },
        )
        assert r_ok.status_code == 200
        assert fake_db.rows["DALTON_CAP_COLLEAGUE_SHARING"] == "false"
        assert fake_db.rows["DALTON_COLLEAGUE_DISPATCH_ENABLED"] == "false"

    def test_file_preview_redaction_shares_full_server_only_secret_set_with_sandbox(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """File preview SecretRedactor redacts AUTOMATION_WEBHOOK_SECRET and all SERVER_ONLY_CREDENTIAL_ENV_NAMES."""
        # Single source of truth: DEPLOYMENT_SECRET_ENV_NAMES covers the full sandbox-rejected set.
        assert set(dalton_settings.SERVER_ONLY_CREDENTIAL_ENV_NAMES).issubset(
            set(dc_catalog.DEPLOYMENT_SECRET_ENV_NAMES)
        )
        assert "AUTOMATION_WEBHOOK_SECRET" in dalton_settings.SERVER_ONLY_CREDENTIAL_ENV_NAMES
        assert "AUTOMATION_WEBHOOK_SECRET" in dc_catalog.DEPLOYMENT_SECRET_ENV_NAMES

        webhook_val = "whsec-test-automation-webhook-0001"
        byok_val = "byok-test-encryption-key-0002"
        monkeypatch.setenv("AUTOMATION_WEBHOOK_SECRET", webhook_val)
        monkeypatch.setenv("BYOK_ENCRYPTION_KEY", byok_val)
        monkeypatch.setattr(setup_env, "_at_start", {})
        dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(1, {}))

        redactor = SecretRedactor()
        redacted = redactor.redact(f"hook={webhook_val} enc={byok_val}")
        assert redacted == "hook=[REDACTED:AUTOMATION_WEBHOOK_SECRET] enc=[REDACTED:BYOK_ENCRYPTION_KEY]"
        assert webhook_val not in redacted
        assert byok_val not in redacted

    def test_put_assist_fallback_model_on_cold_role_policy_cache_never_runs_sync_db_query(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Lane 163 followup 1: PUT DALTON_ASSIST_FALLBACK_MODEL on cold capability cache never hits sync DB."""
        import copy
        import psycopg

        from src.dalton.database import team_model_catalog as tmc_db
        from src.dalton.llm import role_policy
        from src.dalton.services.team_model_catalog import compiled as tmc_compiled
        from src.llms.llm import ModelConfig

        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        key_specs.cache_clear()

        sync_head_spy = create_autospec(
            tmc_db.get_catalog_head_sync,
            spec_set=True,
            side_effect=AssertionError("PUT DALTON_ASSIST_FALLBACK_MODEL must not query sync DB"),
        )
        sync_row_spy = create_autospec(
            tmc_db.get_catalog_row_sync,
            spec_set=True,
            side_effect=AssertionError("PUT DALTON_ASSIST_FALLBACK_MODEL must not query sync DB"),
        )
        psycopg_spy = create_autospec(
            psycopg.connect,
            spec_set=True,
            side_effect=AssertionError("PUT DALTON_ASSIST_FALLBACK_MODEL must not open sync psycopg conn"),
        )
        monkeypatch.setattr(tmc_db, "get_catalog_head_sync", sync_head_spy)
        monkeypatch.setattr(tmc_db, "get_catalog_row_sync", sync_row_spy)
        monkeypatch.setattr(psycopg, "connect", psycopg_spy)

        base_compiled = tmc_compiled.get_compiled_catalog_sync(allow_db=False)
        sample_model = next(iter(base_compiled.model_config.llm_config.keys()))
        forbidden_model = "team-forbidden-assist-test"
        custom_llm_cfg = {
            **copy.deepcopy(base_compiled.model_config.llm_config),
            forbidden_model: {"provider": "openai", "visible": True},
        }
        custom_meta = {
            **copy.deepcopy(base_compiled.dalton_meta),
            forbidden_model: {"forbidden_for_roles": True},
        }
        custom_mc = ModelConfig.from_compiled(
            llm_config=custom_llm_cfg,
            manifest=copy.deepcopy(base_compiled.model_config.manifest),
            overlay_stamp=f"{base_compiled.overlay_stamp}|rev:41",
            catalog_revision=41,
        )
        async_compiled = tmc_compiled.CompiledCatalog(
            revision=41,
            payload_sha256="sha-assist-async-41",
            overlay_stamp=base_compiled.overlay_stamp,
            oauth_sync_enabled=base_compiled.oauth_sync_enabled,
            legacy_sync_import_status=base_compiled.legacy_sync_import_status,
            legacy_retired_fingerprint=base_compiled.legacy_retired_fingerprint,
            model_config=custom_mc,
            dalton_meta=custom_meta,
            notional_price_index=base_compiled.notional_price_index,
            task_costs=base_compiled.task_costs,
            antigravity_series=base_compiled.antigravity_series,
            provider_variants=base_compiled.provider_variants,
            variant_bound_urls=base_compiled.variant_bound_urls,
            factory_retired_keys=base_compiled.factory_retired_keys,
            readonly_legacy_retired_keys=base_compiled.readonly_legacy_retired_keys,
            team_retired_keys=base_compiled.team_retired_keys,
            curated_setup=base_compiled.curated_setup,
            payload=base_compiled.payload,
            factory_model_keys=base_compiled.factory_model_keys,
            from_db=True,
        )

        async def _fake_async_catalog(**_kwargs: Any) -> tmc_compiled.CompiledCatalog:
            tmc_compiled.cache_compiled_catalog(async_compiled)
            return async_compiled

        async_cat_spy = create_autospec(
            tmc_compiled.get_compiled_catalog_async,
            side_effect=_fake_async_catalog,
        )
        pool_open_spy = create_autospec(tmc_db.is_conversation_db_pool_open, return_value=True)
        monkeypatch.setattr(tmc_compiled, "get_compiled_catalog_async", async_cat_spy)
        monkeypatch.setattr(tmc_db, "is_conversation_db_pool_open", pool_open_spy)

        fake_db = _FakeEncryptedStore(revision=1, rows={})
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        monkeypatch.setattr(setup_env, "_at_start", {})
        monkeypatch.setattr(
            setup_apply,
            "refresh",
            create_autospec(_ORIG_SETUP_REFRESH, return_value=True),
        )
        monkeypatch.setattr(
            setup_follow,
            "publish_changed",
            create_autospec(_ORIG_PUBLISH_CHANGED, return_value=None),
        )

        client = _make_client()
        try:
            tmc_compiled.reset_catalog_caches_for_tests()
            dc_catalog.invalidate_catalog_llm_specs_cache()
            role_policy.clear_tool_capability_cache()

            # 1. Cold role_policy cache: forbidden model from async team catalog is rejected with 422 and zero sync DB calls.
            r_forb = client.put(
                ENDPOINT,
                headers={"Authorization": "Bearer local-jwt"},
                json={
                    "expected_revision": 1,
                    "values": {"DALTON_ASSIST_FALLBACK_MODEL": forbidden_model},
                },
            )
            assert r_forb.status_code == 422
            assert r_forb.json()["errors"] == [
                {
                    "setting_name": "DALTON_ASSIST_FALLBACK_MODEL",
                    "reason": "forbidden_model_variant",
                }
            ]
            assert sync_head_spy.call_count == 0
            assert sync_row_spy.call_count == 0
            assert psycopg_spy.call_count == 0
            assert async_cat_spy.await_count >= 1

            # 2. Cold role_policy cache again: valid catalog model succeeds with 200 and zero sync DB calls.
            role_policy.clear_tool_capability_cache()
            r_ok = client.put(
                ENDPOINT,
                headers={"Authorization": "Bearer local-jwt"},
                json={
                    "expected_revision": 1,
                    "values": {"DALTON_ASSIST_FALLBACK_MODEL": sample_model},
                },
            )
            assert r_ok.status_code == 200
            assert fake_db.rows["DALTON_ASSIST_FALLBACK_MODEL"] == sample_model
            assert sync_head_spy.call_count == 0
            assert sync_row_spy.call_count == 0
            assert psycopg_spy.call_count == 0
        finally:
            tmc_compiled.reset_catalog_caches_for_tests()
            dc_catalog.invalidate_catalog_llm_specs_cache()
            role_policy.clear_tool_capability_cache()

    def test_transient_team_catalog_failure_retains_last_catalog_and_fails_cold_without_reexposing_delisted_provider(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Lane 163 followup 2: transient catalog query failure never re-exposes delisted providers or re-exports secrets."""
        import asyncio
        import copy

        from src.dalton.database import team_model_catalog as tmc_db
        from src.dalton.deployment_credentials import hooks as dc_hooks
        from src.dalton.deployment_credentials import router as dc_router
        from src.dalton.services.team_model_catalog import compiled as tmc_compiled
        from src.llms.llm import ModelConfig

        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        key_specs.cache_clear()

        ds_secret = "sk-deepseek-delisted-secret-0001"
        fake_db = _FakeEncryptedStore(revision=3, rows={"DEEPSEEK_API_KEY": ds_secret})
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        monkeypatch.setattr(setup_env, "_at_start", {})
        monkeypatch.setattr(
            dc_router,
            "read_existing_cloud_computer_counts",
            create_autospec(
                dc_router.read_existing_cloud_computer_counts,
                return_value={"daytona": 0, "e2b": 0},
            ),
        )

        # Build a DB-backed compiled catalog where deepseek has all its models delisted.
        base_compiled = tmc_compiled.get_compiled_catalog_sync(allow_db=False)
        delisted_llm_config = {
            k: v
            for k, v in base_compiled.model_config.llm_config.items()
            if str((v or {}).get("provider") or "").lower() != "deepseek"
        }
        delisted_mc = ModelConfig.from_compiled(
            llm_config=delisted_llm_config,
            manifest=copy.deepcopy(base_compiled.model_config.manifest),
            overlay_stamp=f"{base_compiled.overlay_stamp}|rev:7",
            catalog_revision=7,
        )
        delisted_compiled = tmc_compiled.CompiledCatalog(
            revision=7,
            payload_sha256="sha-delisted-rev-7",
            overlay_stamp=base_compiled.overlay_stamp,
            oauth_sync_enabled=base_compiled.oauth_sync_enabled,
            legacy_sync_import_status=base_compiled.legacy_sync_import_status,
            legacy_retired_fingerprint=base_compiled.legacy_retired_fingerprint,
            model_config=delisted_mc,
            dalton_meta=base_compiled.dalton_meta,
            notional_price_index=base_compiled.notional_price_index,
            task_costs=base_compiled.task_costs,
            antigravity_series=base_compiled.antigravity_series,
            provider_variants=base_compiled.provider_variants,
            variant_bound_urls=base_compiled.variant_bound_urls,
            factory_retired_keys=base_compiled.factory_retired_keys,
            readonly_legacy_retired_keys=base_compiled.readonly_legacy_retired_keys,
            team_retired_keys=base_compiled.team_retired_keys,
            curated_setup=base_compiled.curated_setup,
            payload=base_compiled.payload,
            factory_model_keys=base_compiled.factory_model_keys,
            from_db=True,
        )

        client = _make_client()
        try:
            tmc_compiled.reset_catalog_caches_for_tests()
            dc_catalog.invalidate_catalog_llm_specs_cache()
            tmc_compiled.cache_compiled_catalog(delisted_compiled)

            pool_open_spy = create_autospec(tmc_db.is_conversation_db_pool_open, return_value=True)
            failing_head_async = create_autospec(
                tmc_db.get_catalog_head,
                side_effect=RuntimeError("transient PG timeout"),
            )
            failing_head_sync = create_autospec(
                tmc_db.get_catalog_head_sync,
                side_effect=RuntimeError("transient PG timeout"),
            )
            monkeypatch.setattr(tmc_db, "is_conversation_db_pool_open", pool_open_spy)
            monkeypatch.setattr(tmc_db, "get_catalog_head", failing_head_async)
            monkeypatch.setattr(tmc_db, "get_catalog_head_sync", failing_head_sync)

            # Part A (warm worker): transient DB failure retains last known DB catalog rev 7.
            retained_async = asyncio.run(tmc_compiled.get_compiled_catalog_async(fail_on_db_error=True))
            retained_sync = tmc_compiled.get_compiled_catalog_sync(fail_on_db_error=True)
            assert retained_async.revision == 7 and retained_async.from_db is True
            assert retained_sync.revision == 7 and retained_sync.from_db is True

            # GET must NOT re-expose delisted provider, and effective_values must NOT re-export its secret.
            r_warm = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
            assert r_warm.status_code == 200
            warm_names = {f["name"] for f in r_warm.json()["fields"]}
            assert "DEEPSEEK_API_KEY" not in warm_names
            assert setup_env.effective_values(fake_db.rows).get("DEEPSEEK_API_KEY") is None

            # Part B (cold worker): GET, PUT, and POST /test all degrade gracefully:
            # non-LLM fields stay visible/editable/testable; GET marks model_catalog_available=False
            # and omits LLM fields (never re-exposing delisted providers); PUT and /test reject
            # catalog-dependent LLM fields with 503 team_model_catalog_unavailable.
            from src.dalton.deployment_credentials import probes as dc_probes

            tmc_compiled.reset_catalog_caches_for_tests()
            dc_catalog.invalidate_catalog_llm_specs_cache()
            monkeypatch.setattr(
                setup_apply,
                "refresh",
                create_autospec(_ORIG_SETUP_REFRESH, return_value={}),
            )
            monkeypatch.setattr(
                setup_follow,
                "publish_changed",
                create_autospec(setup_follow.publish_changed, return_value=None),
            )
            google_probe_spy = create_autospec(
                dc_probes.probe_google_oauth,
                return_value=dc_probes.ProbeResult(
                    ok=True,
                    network_reachable=True,
                    credentials_valid=True,
                    verdict="valid",
                    detail_code="google_oauth_verified",
                ),
            )
            monkeypatch.setattr(dc_probes, "probe_google_oauth", google_probe_spy)

            r_cold = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
            assert r_cold.status_code == 200
            cold_body = r_cold.json()
            assert cold_body["model_catalog_available"] is False
            cold_names = {f["name"] for f in cold_body["fields"]}
            assert "DEEPSEEK_API_KEY" not in cold_names
            assert "OPENAI_API_KEY" not in cold_names
            assert "FMP_API_KEY" in cold_names
            assert "DALTON_GOOGLE_OAUTH_CLIENT_ID" in cold_names
            assert "DALTON_CAP_GOOGLE_CALENDAR" in cold_names
            assert "DALTON_FEISHU_APP_ID" in cold_names

            # Non-LLM PUT succeeds with 200; LLM PUT returns 503 team_model_catalog_unavailable.
            r_put_fmp = client.put(
                ENDPOINT,
                headers={"Authorization": "Bearer local-jwt"},
                json={"expected_revision": 3, "values": {"FMP_API_KEY": "fmp-cold-ok-0001"}},
            )
            assert r_put_fmp.status_code == 200
            assert fake_db.rows["FMP_API_KEY"] == "fmp-cold-ok-0001"

            r_put_llm = client.put(
                ENDPOINT,
                headers={"Authorization": "Bearer local-jwt"},
                json={
                    "expected_revision": fake_db.revision,
                    "values": {"DEEPSEEK_API_KEY": "sk-ds-should-503-0001"},
                },
            )
            assert r_put_llm.status_code == 503
            assert r_put_llm.json() == {"code": "team_model_catalog_unavailable"}

            # Non-LLM probe succeeds with 200; LLM probe returns 503 team_model_catalog_unavailable.
            r_probe_google = client.post(
                f"{ENDPOINT}/test",
                headers={"Authorization": "Bearer local-jwt"},
                json={
                    "target": "google_oauth",
                    "values": {
                        "DALTON_GOOGLE_OAUTH_CLIENT_ID": "12345.apps.googleusercontent.com",
                        "DALTON_GOOGLE_OAUTH_CLIENT_SECRET": "GOCSPX-test-secret-0001",
                    },
                },
            )
            assert r_probe_google.status_code == 200
            assert r_probe_google.json()["ok"] is True

            r_probe_llm = client.post(
                f"{ENDPOINT}/test",
                headers={"Authorization": "Bearer local-jwt"},
                json={"target": "deepseek_llm", "values": {"DEEPSEEK_API_KEY": "sk-ds-0001"}},
            )
            assert r_probe_llm.status_code == 503
            assert r_probe_llm.json() == {"code": "team_model_catalog_unavailable"}

            cold_state = asyncio.run(dc_hooks.read_dalton_snapshot_state())
            assert cold_state is not None
            assert cold_state.catalog_unavailable is True
            assert setup_env.effective_values(cold_state.rows).get("DEEPSEEK_API_KEY") is None
            dc_hooks.commit_dalton_snapshot(cold_state)
        finally:
            tmc_compiled.reset_catalog_caches_for_tests()
            dc_catalog.invalidate_catalog_llm_specs_cache()

    def test_cold_start_catalog_head_error_still_exports_saved_fmp_and_sandbox_on_boot_and_refresh(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Review item 1: cold-start catalog head failure only affects Class d LLM keys; FMP and sandbox still export on boot and refresh."""
        import asyncio
        import logging
        import os

        from src.dalton.database import team_model_catalog as tmc_db
        from src.dalton.deployment_credentials import hooks as dc_hooks
        from src.dalton.deployment_credentials import worker_status as dc_worker_status
        from src.dalton.services.team_model_catalog import compiled as tmc_compiled
        from src.server.services.setup_settings import apply as setup_apply

        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-env-cold-0001")
        monkeypatch.delenv("FMP_API_KEY", raising=False)
        monkeypatch.delenv("SANDBOX_PROVIDER", raising=False)
        monkeypatch.delenv("DAYTONA_API_KEY", raising=False)
        monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
        key_specs.cache_clear()

        saved_rows = {
            "FMP_API_KEY": "fmp-saved-cold-0001",
            "SANDBOX_PROVIDER": "daytona",
            "DAYTONA_API_KEY": "daytona-saved-cold-0001",
            "DEEPSEEK_API_KEY": "sk-deepseek-saved-should-wait-0001",
        }
        fake_db = _FakeEncryptedStore(revision=4, rows=saved_rows)
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        monkeypatch.setattr(setup_env, "_at_start", None)
        monkeypatch.setattr(setup_apply, "_unapplied", set())
        monkeypatch.setattr(
            setup_apply,
            "_current_config",
            create_autospec(setup_apply._current_config, return_value=None),
        )
        monkeypatch.setattr(
            setup_apply,
            "_reset_market_data",
            create_autospec(setup_apply._reset_market_data, return_value=None),
        )
        monkeypatch.setattr(
            dc_hooks,
            "report_worker_applied_state",
            create_autospec(dc_worker_status.report_worker_applied_state, return_value=None),
        )

        pool_open_spy = create_autospec(tmc_db.is_conversation_db_pool_open, return_value=True)
        failing_head_async = create_autospec(
            tmc_db.get_catalog_head,
            side_effect=TimeoutError("cold PG catalog head timeout"),
        )
        monkeypatch.setattr(tmc_db, "is_conversation_db_pool_open", pool_open_spy)
        monkeypatch.setattr(tmc_db, "get_catalog_head", failing_head_async)

        try:
            tmc_compiled.reset_catalog_caches_for_tests()
            dc_catalog.invalidate_catalog_llm_specs_cache()

            with caplog.at_level(logging.WARNING):
                asyncio.run(setup_apply.load_at_boot())

            # Batches 1–3 (FMP + sandbox provider & Daytona key) exported normally from DB.
            assert os.environ.get("FMP_API_KEY") == "fmp-saved-cold-0001"
            assert os.environ.get("SANDBOX_PROVIDER") == "daytona"
            assert os.environ.get("DAYTONA_API_KEY") == "daytona-saved-cold-0001"
            # Class d LLM keys keep env values and do NOT export unverified DB rows.
            assert os.environ.get("OPENAI_API_KEY") == "sk-openai-env-cold-0001"
            assert os.environ.get("DEEPSEEK_API_KEY") is None
            assert dc_snapshot.get_credential_group("deepseek_llm").source == "unset"
            assert any(
                "Team model catalog unavailable during deployment settings snapshot" in rec.message
                for rec in caplog.records
            )

            # Subsequent refresh() during continued catalog outage must also succeed and apply Batch 2 updates.
            fake_db.rows["FMP_API_KEY"] = "fmp-saved-cold-0002"
            fake_db.revision = 5
            refreshed = asyncio.run(setup_apply.refresh())
            assert refreshed["FMP_API_KEY"] == "fmp-saved-cold-0002"
            assert os.environ.get("FMP_API_KEY") == "fmp-saved-cold-0002"
            assert os.environ.get("SANDBOX_PROVIDER") == "daytona"
            assert os.environ.get("DEEPSEEK_API_KEY") is None
            assert os.environ.get("OPENAI_API_KEY") == "sk-openai-env-cold-0001"
        finally:
            tmc_compiled.reset_catalog_caches_for_tests()
            dc_catalog.invalidate_catalog_llm_specs_cache()

    def test_out_of_order_catalog_load_never_regresses_last_db_pointer_or_cache_hit_fields(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review item 4: out-of-order older DB revision cannot overwrite newer last-DB pointer; cache hit uses newer object."""
        import asyncio
        import copy

        from src.dalton.database import team_model_catalog as tmc_db
        from src.dalton.deployment_credentials import router as dc_router
        from src.dalton.services.team_model_catalog import compiled as tmc_compiled
        from src.llms.llm import ModelConfig

        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        key_specs.cache_clear()

        fake_db = _FakeEncryptedStore(revision=2, rows={"DEEPSEEK_API_KEY": "sk-ds-delisted-0002"})
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        monkeypatch.setattr(setup_env, "_at_start", {})
        monkeypatch.setattr(
            dc_router,
            "read_existing_cloud_computer_counts",
            create_autospec(
                dc_router.read_existing_cloud_computer_counts,
                return_value={"daytona": 0, "e2b": 0},
            ),
        )

        base_compiled = tmc_compiled.get_compiled_catalog_sync(allow_db=False)
        rev1_mc = ModelConfig.from_compiled(
            llm_config=copy.deepcopy(base_compiled.model_config.llm_config),
            manifest=copy.deepcopy(base_compiled.model_config.manifest),
            overlay_stamp=f"{base_compiled.overlay_stamp}|rev:1",
            catalog_revision=1,
        )
        rev1_compiled = tmc_compiled.CompiledCatalog(
            revision=1,
            payload_sha256="sha-rev-1",
            overlay_stamp=base_compiled.overlay_stamp,
            oauth_sync_enabled=base_compiled.oauth_sync_enabled,
            legacy_sync_import_status="not_applicable",
            legacy_retired_fingerprint=base_compiled.legacy_retired_fingerprint,
            model_config=rev1_mc,
            dalton_meta=base_compiled.dalton_meta,
            notional_price_index=base_compiled.notional_price_index,
            task_costs=base_compiled.task_costs,
            antigravity_series=base_compiled.antigravity_series,
            provider_variants=base_compiled.provider_variants,
            variant_bound_urls=base_compiled.variant_bound_urls,
            factory_retired_keys=base_compiled.factory_retired_keys,
            readonly_legacy_retired_keys=base_compiled.readonly_legacy_retired_keys,
            team_retired_keys=base_compiled.team_retired_keys,
            curated_setup=base_compiled.curated_setup,
            payload=base_compiled.payload,
            factory_model_keys=base_compiled.factory_model_keys,
            from_db=True,
        )
        delisted_llm_config = {
            k: v
            for k, v in base_compiled.model_config.llm_config.items()
            if str((v or {}).get("provider") or "").lower() != "deepseek"
        }
        rev2_mc = ModelConfig.from_compiled(
            llm_config=delisted_llm_config,
            manifest=copy.deepcopy(base_compiled.model_config.manifest),
            overlay_stamp=f"{base_compiled.overlay_stamp}|rev:2",
            catalog_revision=2,
        )
        rev2_compiled = tmc_compiled.CompiledCatalog(
            revision=2,
            payload_sha256="sha-rev-2",
            overlay_stamp=base_compiled.overlay_stamp,
            oauth_sync_enabled=base_compiled.oauth_sync_enabled,
            legacy_sync_import_status="not_applicable",
            legacy_retired_fingerprint=base_compiled.legacy_retired_fingerprint,
            model_config=rev2_mc,
            dalton_meta=base_compiled.dalton_meta,
            notional_price_index=base_compiled.notional_price_index,
            task_costs=base_compiled.task_costs,
            antigravity_series=base_compiled.antigravity_series,
            provider_variants=base_compiled.provider_variants,
            variant_bound_urls=base_compiled.variant_bound_urls,
            factory_retired_keys=base_compiled.factory_retired_keys,
            readonly_legacy_retired_keys=base_compiled.readonly_legacy_retired_keys,
            team_retired_keys=base_compiled.team_retired_keys,
            curated_setup=base_compiled.curated_setup,
            payload=base_compiled.payload,
            factory_model_keys=base_compiled.factory_model_keys,
            from_db=True,
        )

        client = _make_client()
        try:
            tmc_compiled.reset_catalog_caches_for_tests()
            dc_catalog.invalidate_catalog_llm_specs_cache()

            # Request B caches rev 2 (DeepSeek delisted), then delayed Request A caches rev 1.
            tmc_compiled.cache_compiled_catalog(rev2_compiled)
            tmc_compiled.cache_compiled_catalog(rev1_compiled)

            assert tmc_compiled.get_cached_compiled_catalog_no_io() is rev2_compiled
            assert dc_catalog.get_in_memory_model_config() is rev2_mc

            # Confirm DB head at rev 2 hits cache and continues using rev 2 for GET and export.
            monkeypatch.setattr(
                tmc_db,
                "is_conversation_db_pool_open",
                create_autospec(tmc_db.is_conversation_db_pool_open, return_value=True),
            )
            monkeypatch.setattr(
                tmc_db,
                "get_catalog_head",
                create_autospec(
                    tmc_db.get_catalog_head,
                    return_value={
                        "revision": 2,
                        "legacy_sync_import_status": "not_applicable",
                        "last_known_legacy_retired": [],
                    },
                ),
            )
            hit = asyncio.run(tmc_compiled.get_compiled_catalog_async(fail_on_db_error=True))
            assert hit is rev2_compiled
            assert dc_catalog.get_in_memory_model_config() is rev2_mc

            r_get = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
            assert r_get.status_code == 200
            assert "DEEPSEEK_API_KEY" not in {f["name"] for f in r_get.json()["fields"]}
            assert setup_env.effective_values(fake_db.rows).get("DEEPSEEK_API_KEY") is None
        finally:
            tmc_compiled.reset_catalog_caches_for_tests()
            dc_catalog.invalidate_catalog_llm_specs_cache()

    def test_disabling_llm_provider_preserves_shared_embedding_keys_while_archive_uses_them(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review item 5: GEMINI_API_KEY / GOOGLE_API_KEY (and OPENAI_API_KEY) remain exported while active embeddings use that provider."""
        import os

        monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 4)
        monkeypatch.setenv("DALTON_PROFILE", "everflow")
        monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
        key_specs.cache_clear()

        google_key = "AIza-shared-embedding-google-0001"
        gemini_key = "AIza-shared-embedding-gemini-0002"
        monkeypatch.setenv("GOOGLE_API_KEY", google_key)
        monkeypatch.setenv("GEMINI_API_KEY", gemini_key)
        monkeypatch.setattr(
            setup_env,
            "_at_start",
            {"GOOGLE_API_KEY": google_key, "GEMINI_API_KEY": gemini_key},
        )

        # Everflow defaults enable CONVERSATION_ARCHIVE with Gemini embeddings:
        # disabling Gemini chat models MUST keep GEMINI_API_KEY and GOOGLE_API_KEY exported.
        eff_keep = setup_env.effective_values({"DALTON_DISABLED_PROVIDERS": "gemini"})
        assert eff_keep.get("GEMINI_API_KEY") == gemini_key
        assert eff_keep.get("GOOGLE_API_KEY") == google_key
        setup_env.export({"DALTON_DISABLED_PROVIDERS": "gemini"})
        assert os.environ.get("GEMINI_API_KEY") == gemini_key
        assert os.environ.get("GOOGLE_API_KEY") == google_key

        # Switching archive off removes both keys when Gemini chat models remain disabled.
        eff_off = setup_env.effective_values(
            {
                "DALTON_DISABLED_PROVIDERS": "gemini",
                "DALTON_CAP_CONVERSATION_ARCHIVE": "false",
            }
        )
        assert eff_off.get("GEMINI_API_KEY") is None
        assert eff_off.get("GOOGLE_API_KEY") is None

        # Switching embedding provider to OpenAI removes Gemini keys and keeps OPENAI_API_KEY if disabled.
        openai_key = "sk-shared-embedding-openai-0003"
        monkeypatch.setenv("OPENAI_API_KEY", openai_key)
        monkeypatch.setattr(
            setup_env,
            "_at_start",
            {
                "GOOGLE_API_KEY": google_key,
                "GEMINI_API_KEY": gemini_key,
                "OPENAI_API_KEY": openai_key,
            },
        )
        eff_openai_emb = setup_env.effective_values(
            {
                "DALTON_DISABLED_PROVIDERS": "gemini,openai",
                "DALTON_EMBEDDING_PROVIDER": "openai",
            }
        )
        assert eff_openai_emb.get("GEMINI_API_KEY") is None
        assert eff_openai_emb.get("GOOGLE_API_KEY") is None
        assert eff_openai_emb.get("OPENAI_API_KEY") == openai_key

    def test_probe_accepts_unsaved_capability_drafts_without_persisting_and_get_reports_whisper_worker_eligible(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Review items 7 & 8: POST /test honors unsaved capability_drafts without DB writes; GET exposes whisper_worker_eligible."""
        from src.dalton.deployment_credentials import probes as dc_probes
        from src.dalton.deployment_credentials import router as dc_router

        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.delenv("DALTON_ASR_WORKER_MODE", raising=False)
        monkeypatch.delenv("DALTON_CAP_CONVERSATION_ARCHIVE", raising=False)
        monkeypatch.delenv("DALTON_CAP_TRANSCRIPTION", raising=False)
        key_specs.cache_clear()

        fake_db = _FakeEncryptedStore(revision=1, rows={})
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        monkeypatch.setattr(setup_env, "_at_start", {})
        monkeypatch.setattr(
            dc_router,
            "read_existing_cloud_computer_counts",
            create_autospec(
                dc_router.read_existing_cloud_computer_counts,
                return_value={"daytona": 0, "e2b": 0},
            ),
        )
        emb_probe_spy = create_autospec(
            dc_probes.probe_embedding,
            return_value=dc_probes.ProbeResult(
                ok=True,
                network_reachable=True,
                credentials_valid=True,
                verdict="valid",
                detail_code="embedding_verified",
            ),
        )
        monkeypatch.setattr(dc_probes, "probe_embedding", emb_probe_spy)

        client = _make_client()

        # Item 8: Core default reports whisper_worker_eligible=True; seed_asr reports False.
        r_core = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert r_core.status_code == 200
        assert r_core.json()["whisper_worker_eligible"] is True

        monkeypatch.setenv("DALTON_ASR_WORKER_MODE", "seed_asr")
        r_seed = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert r_seed.status_code == 200
        assert r_seed.json()["whisper_worker_eligible"] is False
        monkeypatch.delenv("DALTON_ASR_WORKER_MODE", raising=False)

        # Item 7: Probing embedding while archive is off returns 422 owner_disabled without draft.
        r_disabled = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "target": "embedding",
                "expected_revision": 1,
                "values": {
                    "DALTON_EMBEDDING_PROVIDER": "openai",
                    "DALTON_EMBEDDING_API_KEY": "sk-emb-probe-draft-0001",
                },
            },
        )
        assert r_disabled.status_code == 422
        assert r_disabled.json()["errors"] == [
            {"setting_name": "DALTON_EMBEDDING_PROVIDER", "reason": "owner_disabled"}
        ]

        # Passing unsaved capability_drafts enables owner check in memory without mutating DB.
        r_draft_ok = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "target": "embedding",
                "expected_revision": 1,
                "values": {
                    "DALTON_EMBEDDING_PROVIDER": "openai",
                    "DALTON_EMBEDDING_API_KEY": "sk-emb-probe-draft-0001",
                },
                "capability_drafts": {"DALTON_CAP_CONVERSATION_ARCHIVE": True},
            },
        )
        assert r_draft_ok.status_code == 200
        assert r_draft_ok.json()["ok"] is True
        assert fake_db.rows == {}
        assert fake_db.revision == 1
        assert emb_probe_spy.await_count == 1

        # Unknown key in capability_drafts is rejected with redacted _unknown.
        r_bad_cap = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "target": "embedding",
                "expected_revision": 1,
                "values": {},
                "capability_drafts": {"NOT_A_CAP": True},
            },
        )
        assert r_bad_cap.status_code == 422
        assert r_bad_cap.json()["errors"] == [
            {"setting_name": "_unknown", "reason": "unknown_setting"}
        ]

    def test_whisper_eligibility_matches_worker_registry_auto_and_channel_saved_switch_states(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Round 3 items 4 & 5: Everflow auto + Whisper base URL resolves whisper_worker_eligible=True; GET exposes saved channel subordinate switch states while gateway is off."""
        from src.dalton.deployment_credentials import router as dc_router
        from src.dalton.transcription_service import worker_registry

        monkeypatch.setenv("DALTON_PROFILE", "everflow")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.delenv("DALTON_ASR_WORKER_MODE", raising=False)
        for seed_key in worker_registry._SEED_ASR_HINT_KEYS:
            monkeypatch.delenv(seed_key, raising=False)
        monkeypatch.delenv("DALTON_WHISPER_API_BASE_URL", raising=False)
        monkeypatch.delenv("DALTON_WHISPER_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        key_specs.cache_clear()

        fake_db = _FakeEncryptedStore(
            revision=2,
            rows={
                "DALTON_CAP_CHANNEL_GATEWAY": "false",
                "DALTON_CAP_CHANNEL_DISCORD": "true",
                "DALTON_CAP_CHANNEL_FEISHU": "false",
                "DALTON_CAP_CHANNEL_WEIXIN": "false",
            },
        )
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        monkeypatch.setattr(setup_env, "_at_start", {})
        monkeypatch.setattr(
            dc_router,
            "read_existing_cloud_computer_counts",
            create_autospec(
                dc_router.read_existing_cloud_computer_counts,
                return_value={"daytona": 0, "e2b": 0},
            ),
        )

        client = _make_client()

        # 1. Everflow default (researchdata_bridge on, auto, no Whisper hints) -> seed_asr -> False.
        r_default = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert r_default.status_code == 200
        body_default = r_default.json()
        assert body_default["whisper_worker_eligible"] is False
        # Item 4: Even while gateway is off, GET includes saved subordinate switch states for draft fidelity.
        sub_states = body_default["channel_subordinate_switch_states"]
        assert sub_states["DALTON_CAP_CHANNEL_DISCORD"] is True
        assert sub_states["DALTON_CAP_CHANNEL_FEISHU"] is False
        assert sub_states["DALTON_CAP_CHANNEL_WEIXIN"] is False

        # 2. Item 5: Everflow with researchdata_bridge on, auto mode, Whisper endpoint configured,
        #    and no Seed ASR hints -> worker_registry selects whisper -> whisper_worker_eligible=True.
        monkeypatch.setenv("DALTON_WHISPER_API_BASE_URL", "https://whisper.example.com/v1")
        monkeypatch.setattr(
            setup_env,
            "_at_start",
            {"DALTON_WHISPER_API_BASE_URL": "https://whisper.example.com/v1"},
        )
        assert worker_registry.select_worker_adapter() == "whisper"
        r_wh = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert r_wh.status_code == 200
        assert r_wh.json()["whisper_worker_eligible"] is True


class TestStep4gPluginAndWebProviderBlueprints:
    """Step 4g: Class c plugin deployment_blueprints and web_providers dynamic summarization."""

    def test_plugin_deployment_blueprints_parsed_and_isolated_from_personal_vault(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Bundled plugin manifests parse into MCPServerConfig.deployment_blueprints without leaking into personal vault_blueprints."""
        from ptc_agent.config.plugins import bundled_deployment_blueprints, bundled_mcp_servers
        from src.server.app import setup as server_setup
        from src.server.app import user_vault

        servers_by_name = {srv.name: srv for srv in bundled_mcp_servers()}
        assert [bp.name for bp in servers_by_name["dalton_sec"].deployment_blueprints] == [
            "SEC_USER_AGENT"
        ]
        assert [bp.name for bp in servers_by_name["price_data"].deployment_blueprints] == [
            "FMP_API_KEY"
        ]
        assert [bp.name for bp in servers_by_name["fundamentals"].deployment_blueprints] == [
            "FMP_API_KEY",
            "SEC_USER_AGENT",
        ]
        assert [bp.name for bp in servers_by_name["macro"].deployment_blueprints] == [
            "FMP_API_KEY"
        ]
        assert [bp.name for bp in servers_by_name["firecrawl"].deployment_blueprints] == [
            "FIRECRAWL_API_KEY"
        ]
        for srv_name in ("dalton_sec", "price_data", "fundamentals", "macro", "firecrawl"):
            assert servers_by_name[srv_name].vault_blueprints == []

        # Personal vault blueprint collection must ignore deployment_blueprints.
        from ptc_agent.config.agent import AgentConfig
        from ptc_agent.config.core import MCPConfig

        fake_cfg = create_autospec(AgentConfig, instance=True)
        fake_cfg.mcp = MCPConfig(
            servers=[
                servers_by_name["dalton_sec"],
                servers_by_name["price_data"],
                servers_by_name["fundamentals"],
                servers_by_name["firecrawl"],
            ]
        )
        monkeypatch.setattr(server_setup, "agent_config", fake_cfg)
        assert user_vault._collect_config_blueprints() == {}

        # Dynamic plugin catalog specs aggregate owners without duplicating Firecrawl's web-provider pool.
        raw_bps = bundled_deployment_blueprints(include_disabled=True)
        assert any(
            item.plugin_name == "firecrawl" and item.blueprint.name == "FIRECRAWL_API_KEY"
            for item in raw_bps
        )
        plugin_specs = {
            spec.name: spec for spec in dc_catalog.iter_all_plugin_deployment_field_specs()
        }
        assert set(plugin_specs.keys()) == {"SEC_USER_AGENT", "FMP_API_KEY"}
        assert plugin_specs["SEC_USER_AGENT"].owner == dc_catalog.PluginOwner(
            plugins=("dalton-sec", "langalpha-market-data"),
            servers=(
                ("dalton-sec", "dalton_sec"),
                ("langalpha-market-data", "fundamentals"),
            ),
        )
        assert plugin_specs["FMP_API_KEY"].owner == dc_catalog.PluginOwner(
            plugins=("langalpha-market-data",),
            servers=(
                ("langalpha-market-data", "price_data"),
                ("langalpha-market-data", "fundamentals"),
                ("langalpha-market-data", "macro"),
            ),
        )

    def test_disabling_plugin_hides_fmp_and_sec_preserves_saved_read_and_probe_contract(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Disabling plugins hides FMP/SEC rows, rejects PUT/probe with 422 owner_disabled, pauses export, and preserves saved contract."""
        from src.dalton import capabilities as dalton_caps
        from src.dalton.deployment_credentials import router as dc_router
        import httpx

        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.delenv("FMP_API_KEY", raising=False)
        monkeypatch.delenv("SEC_USER_AGENT", raising=False)
        key_specs.cache_clear()
        monkeypatch.setattr(setup_env, "_at_start", {})
        monkeypatch.setattr(
            setup_apply,
            "refresh",
            create_autospec(_ORIG_SETUP_REFRESH, return_value=True),
        )
        monkeypatch.setattr(
            setup_follow,
            "publish_changed",
            create_autospec(_ORIG_PUBLISH_CHANGED, return_value=None),
        )
        monkeypatch.setattr(
            dc_router,
            "read_existing_cloud_computer_counts",
            create_autospec(
                dc_router.read_existing_cloud_computer_counts,
                return_value={"daytona": 0, "e2b": 0},
            ),
        )

        fmp_secret = "fmp-saved-step4g-0001"
        sec_ua = "DaltonStep4g research@acme-capital.org"
        fake_db = _FakeEncryptedStore(
            revision=1,
            rows={"FMP_API_KEY": fmp_secret, "SEC_USER_AGENT": sec_ua},
        )
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(1, fake_db.rows))
        client = _make_client()

        def _fmp_probe_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            _ = (args, kwargs)
            return httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(200, json=[{"symbol": "AAPL"}])
                )
            )

        monkeypatch.setattr(
            dc_probes,
            "create_probe_http_client",
            create_autospec(_ORIG_CREATE_PROBE_HTTP_CLIENT, side_effect=_fmp_probe_client),
        )

        # 1. Enabled baseline: both fields shown, exported, readable via get_credential_group, and probable.
        g_on = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g_on.status_code == 200
        by_name_on = {f["name"]: f for f in g_on.json()["fields"]}
        assert "FMP_API_KEY" in by_name_on
        assert by_name_on["FMP_API_KEY"]["owner"] == {
            "kind": "plugin",
            "plugins": ["langalpha-market-data"],
        }
        assert "SEC_USER_AGENT" in by_name_on
        assert by_name_on["SEC_USER_AGENT"]["owner"] == {
            "kind": "plugin",
            "plugins": ["dalton-sec", "langalpha-market-data"],
        }
        assert setup_env.effective_values(fake_db.rows)["FMP_API_KEY"] == fmp_secret
        assert dc_snapshot.get_credential_group("fmp").values["FMP_API_KEY"] == fmp_secret
        p_on = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={"target": "fmp", "expected_revision": 1},
        )
        assert p_on.status_code == 200
        assert p_on.json()["verdict"] == "valid"

        # 2. Disable langalpha-market-data only: FMP_API_KEY hidden/blocked/paused; SEC_USER_AGENT stays via dalton-sec.
        orig_plugin_enabled = dalton_caps.is_bundled_plugin_enabled_by_capability
        disabled_plugins: set[str] = {"langalpha-market-data"}

        def _plugin_gate(bundle_name: str | None, **kwargs: Any) -> bool:
            norm = str(bundle_name or "").strip().replace("_", "-")
            if norm in disabled_plugins:
                return False
            return orig_plugin_enabled(bundle_name, **kwargs)

        monkeypatch.setattr(
            dalton_caps,
            "is_bundled_plugin_enabled_by_capability",
            create_autospec(orig_plugin_enabled, side_effect=_plugin_gate),
        )

        for prof in ("core", "everflow"):
            monkeypatch.setenv("DALTON_PROFILE", prof)
            g_no_fmp = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
            assert g_no_fmp.status_code == 200
            names_no_fmp = {f["name"] for f in g_no_fmp.json()["fields"]}
            assert "FMP_API_KEY" not in names_no_fmp
            assert "SEC_USER_AGENT" in names_no_fmp

        monkeypatch.setenv("DALTON_PROFILE", "core")
        r_put_fmp = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={"expected_revision": 1, "values": {"FMP_API_KEY": "fmp-blocked-0002"}},
        )
        assert r_put_fmp.status_code == 422
        assert r_put_fmp.json()["errors"] == [
            {"setting_name": "FMP_API_KEY", "reason": "owner_disabled"}
        ]
        assert "fmp-blocked-0002" not in r_put_fmp.text

        p_fmp_blocked = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={"target": "fmp", "expected_revision": 1},
        )
        assert p_fmp_blocked.status_code == 422
        assert p_fmp_blocked.json()["errors"] == [
            {"setting_name": "FMP_API_KEY", "reason": "owner_disabled"}
        ]

        # Runtime export pauses while saved DB row & get_credential_group("fmp") contract stay intact.
        assert setup_env.effective_values(fake_db.rows)["FMP_API_KEY"] is None
        assert fake_db.rows["FMP_API_KEY"] == fmp_secret
        fmp_res = dc_snapshot.get_credential_group("fmp")
        assert fmp_res.source == "saved"
        assert fmp_res.ready is True
        assert fmp_res.values["FMP_API_KEY"] == fmp_secret

        # 3. Disable dalton-sec as well: SEC_USER_AGENT hides, rejects PUT, and pauses export.
        disabled_plugins.add("dalton-sec")
        g_no_both = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g_no_both.status_code == 200
        names_no_both = {f["name"] for f in g_no_both.json()["fields"]}
        assert "FMP_API_KEY" not in names_no_both
        assert "SEC_USER_AGENT" not in names_no_both
        r_put_sec = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 1,
                "values": {"SEC_USER_AGENT": "BlockedCorp research@acme-capital.org"},
            },
        )
        assert r_put_sec.status_code == 422
        assert r_put_sec.json()["errors"] == [
            {"setting_name": "SEC_USER_AGENT", "reason": "owner_disabled"}
        ]
        assert setup_env.effective_values(fake_db.rows)["SEC_USER_AGENT"] is None

        # 4. Re-enable both plugins: saved FMP_API_KEY resumes export and probing immediately.
        disabled_plugins.clear()
        assert setup_env.effective_values(fake_db.rows)["FMP_API_KEY"] == fmp_secret
        p_restored = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={"target": "fmp", "expected_revision": 1},
        )
        assert p_restored.status_code == 200
        assert p_restored.json()["verdict"] == "valid"

    def test_disabling_web_provider_hides_search_and_firecrawl_pool_preserves_contract(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Disabling search/fetch web providers hides rows, rejects PUT/pool/probe, pauses export, and preserves firecrawl_keys contract."""
        from src.dalton.deployment_credentials import router as dc_router
        from src.tools.web import manifest as web_manifest
        import httpx

        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        for key in (
            "TAVILY_API_KEY",
            "FIRECRAWL_API_KEY",
            "FIRECRAWL_API_KEY_2",
        ):
            monkeypatch.delenv(key, raising=False)
        key_specs.cache_clear()
        monkeypatch.setattr(setup_env, "_at_start", {})
        monkeypatch.setattr(
            setup_apply,
            "refresh",
            create_autospec(_ORIG_SETUP_REFRESH, return_value=True),
        )
        monkeypatch.setattr(
            setup_follow,
            "publish_changed",
            create_autospec(_ORIG_PUBLISH_CHANGED, return_value=None),
        )
        monkeypatch.setattr(
            dc_router,
            "read_existing_cloud_computer_counts",
            create_autospec(
                dc_router.read_existing_cloud_computer_counts,
                return_value={"daytona": 0, "e2b": 0},
            ),
        )

        tavily_secret = "tvly-step4g-0001"
        fc_secret_1 = "fc-step4g-slot1-0001"
        fc_secret_2 = "fc-step4g-slot2-0002"
        fake_db = _FakeEncryptedStore(
            revision=2,
            rows={
                "TAVILY_API_KEY": tavily_secret,
                "FIRECRAWL_API_KEY": fc_secret_1,
                "FIRECRAWL_API_KEY_2": fc_secret_2,
            },
        )
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(2, fake_db.rows))
        client = _make_client()

        def _fc_probe_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            _ = (args, kwargs)
            return httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(200, json={"success": True})
                )
            )

        monkeypatch.setattr(
            dc_probes,
            "create_probe_http_client",
            create_autospec(_ORIG_CREATE_PROBE_HTTP_CLIENT, side_effect=_fc_probe_client),
        )

        # 1. All 5 search providers + Firecrawl pool are derived from get_web_providers(); LLM keys stay out of web_search.
        g_all = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g_all.status_code == 200
        web_fields = {
            f["name"]: f
            for f in g_all.json()["fields"]
            if f["section"] == "web_search"
        }
        assert set(web_fields.keys()) == {
            "TAVILY_API_KEY",
            "SERPER_API_KEY",
            "EXA_API_KEY",
            "BOCHA_API_KEY",
            "PARALLEL_API_KEY",
            "FIRECRAWL_API_KEY",
        }
        assert web_fields["FIRECRAWL_API_KEY"]["input_kind"] == "secret_list"
        assert web_fields["FIRECRAWL_API_KEY"]["slot_count"] == 2
        assert web_fields["FIRECRAWL_API_KEY"]["owner"] == {
            "kind": "web_provider",
            "provider": "firecrawl",
        }

        p_fc_on = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={"target": "firecrawl_keys", "slot": 1, "expected_revision": 2},
        )
        assert p_fc_on.status_code == 200
        assert p_fc_on.json()["verdict"] == "valid"

        # 2. Disable tavily & firecrawl in get_web_providers(): both hide, reject PUT/pool/probe, and pause export.
        orig_providers = dict(web_manifest.get_web_providers())
        disabled_web: set[str] = {"tavily", "firecrawl"}

        def _filtered_web_providers() -> dict[str, Any]:
            return {k: v for k, v in orig_providers.items() if k not in disabled_web}

        monkeypatch.setattr(
            web_manifest,
            "get_web_providers",
            create_autospec(web_manifest.get_web_providers, side_effect=_filtered_web_providers),
        )

        g_dis = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g_dis.status_code == 200
        web_names_dis = {
            f["name"] for f in g_dis.json()["fields"] if f["section"] == "web_search"
        }
        assert web_names_dis == {
            "SERPER_API_KEY",
            "EXA_API_KEY",
            "BOCHA_API_KEY",
            "PARALLEL_API_KEY",
        }

        r_put_tavily = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={"expected_revision": 2, "values": {"TAVILY_API_KEY": "tvly-blocked-0009"}},
        )
        assert r_put_tavily.status_code == 422
        assert r_put_tavily.json()["errors"] == [
            {"setting_name": "TAVILY_API_KEY", "reason": "owner_disabled"}
        ]

        r_put_fc = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={
                "expected_revision": 2,
                "key_pools": {"firecrawl_keys": [{"value": "fc-blocked-0009"}]},
            },
        )
        assert r_put_fc.status_code == 422
        assert r_put_fc.json()["errors"] == [
            {"setting_name": "FIRECRAWL_API_KEY", "reason": "owner_disabled"}
        ]

        for target in ("tavily", "firecrawl_keys"):
            p_blocked = client.post(
                f"{ENDPOINT}/test",
                headers={"Authorization": "Bearer local-jwt"},
                json={"target": target, "slot": 1 if target == "firecrawl_keys" else None, "expected_revision": 2},
            )
            assert p_blocked.status_code == 422
            assert p_blocked.json()["errors"][0]["reason"] == "owner_disabled"

        eff_dis = setup_env.effective_values(fake_db.rows)
        assert eff_dis["TAVILY_API_KEY"] is None
        assert eff_dis["FIRECRAWL_API_KEY"] is None
        assert eff_dis["FIRECRAWL_API_KEY_2"] is None
        # Saved DB rows and get_credential_group("firecrawl_keys") contract stay unchanged.
        pool_res = dc_snapshot.get_credential_group("firecrawl_keys")
        assert pool_res.source == "saved"
        assert pool_res.ready is True
        assert pool_res.values == {
            "FIRECRAWL_API_KEY": fc_secret_1,
            "FIRECRAWL_API_KEY_2": fc_secret_2,
        }

        # 3. Re-enable providers: rows reappear, export resumes, and firecrawl_keys probe works again.
        disabled_web.clear()
        eff_on = setup_env.effective_values(fake_db.rows)
        assert eff_on["TAVILY_API_KEY"] == tavily_secret
        assert eff_on["FIRECRAWL_API_KEY"] == fc_secret_1
        assert eff_on["FIRECRAWL_API_KEY_2"] == fc_secret_2
        p_fc_restored = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={"target": "firecrawl_keys", "slot": 2, "expected_revision": 2},
        )
        assert p_fc_restored.status_code == 200
        assert p_fc_restored.json()["verdict"] == "valid"

    def test_invalid_web_providers_manifest_does_not_crash_import_or_get(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Any,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Corrupt web_providers.json must not crash GET, hides FIRECRAWL_API_KEY even when Firecrawl MCP is enabled, does not poison key_specs cache, and blocks pool clear."""
        import logging

        from ptc_agent.config.file_utils import clear_config_cache
        from src.dalton.deployment_credentials import router as dc_router
        from src.tools.web import manifest as web_manifest

        # BATCH2_FIELD_SPECS is exposed lazily via PEP 562 __getattr__, not evaluated at import time.
        assert "BATCH2_FIELD_SPECS" not in dc_catalog.__dict__

        bad_manifest = tmp_path / "web_providers.json"
        bad_manifest.write_text("{not valid json", encoding="utf-8")
        # Enable Firecrawl MCP server in real agent_config.yaml to prove parse failure
        # still withholds FIRECRAWL_API_KEY (unlike a valid manifest that omits firecrawl).
        cfg_path = tmp_path / "agent_config.yaml"
        cfg_path.write_text(
            "sandbox:\n"
            "  provider: docker\n"
            "mcp:\n"
            "  servers:\n"
            "    - name: firecrawl\n"
            "      enabled: true\n"
            "search_api: tavily\n",
            encoding="utf-8",
        )

        orig_manifest_path = web_manifest._MANIFEST_PATH
        monkeypatch.setenv("PTC_CONFIG_FILE", str(cfg_path))
        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.delenv("FIRECRAWL_API_KEY", raising=False)
        monkeypatch.setattr(web_manifest, "_MANIFEST_PATH", bad_manifest)
        clear_config_cache()
        web_manifest._load_manifest.cache_clear()
        web_manifest.get_web_providers.cache_clear()
        web_manifest._load_base_web_providers.cache_clear()
        key_specs.cache_clear()
        monkeypatch.setattr(setup_env, "_at_start", {})
        monkeypatch.setattr(
            dc_router,
            "read_existing_cloud_computer_counts",
            create_autospec(
                dc_router.read_existing_cloud_computer_counts,
                return_value={"daytona": 0, "e2b": 0},
            ),
        )
        fake_db = _FakeEncryptedStore(
            revision=1,
            rows={"FIRECRAWL_API_KEY": "fc-keep-on-bad-manifest-0001"},
        )
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(1, fake_db.rows))
        client = _make_client()

        try:
            with caplog.at_level(logging.WARNING, logger="src.dalton.deployment_credentials"):
                assert dc_catalog.iter_all_web_provider_field_specs() == ()
                assert "FIRECRAWL_API_KEY" not in {
                    s.name for s in dc_catalog.iter_all_plugin_deployment_field_specs()
                }
                resp = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})

            assert resp.status_code == 200
            body = resp.json()
            names = {f["name"] for f in body["fields"]}
            for web_key in (
                "TAVILY_API_KEY",
                "SERPER_API_KEY",
                "EXA_API_KEY",
                "BOCHA_API_KEY",
                "PARALLEL_API_KEY",
                "FIRECRAWL_API_KEY",
            ):
                assert web_key not in names
            for non_web_key in (
                "DALTON_GOOGLE_OAUTH_CLIENT_ID",
                "SEC_USER_AGENT",
                "FMP_API_KEY",
                "SANDBOX_PROVIDER",
                "BRAND_NAME",
            ):
                assert non_web_key in names
            assert body["search_routing"]["providers"] == {}
            assert any(
                "web providers manifest" in rec.getMessage().lower()
                for rec in caplog.records
                if rec.levelno >= logging.WARNING
            )

            # Failed manifest load must NOT poison key_specs lru_cache; once manifest recovers,
            # key_specs() populates and caches full web provider specs without manual cache_clear.
            assert key_specs.cache_info().currsize == 0

            # Hidden Firecrawl pool cannot be cleared via PUT while manifest load failed.
            r_clear = client.put(
                ENDPOINT,
                headers={"Authorization": "Bearer local-jwt"},
                json={"expected_revision": 1, "key_pools": {"firecrawl_keys": []}},
            )
            assert r_clear.status_code == 422
            assert r_clear.json()["errors"] == [
                {"setting_name": "FIRECRAWL_API_KEY", "reason": "owner_disabled"}
            ]
            assert fake_db.rows["FIRECRAWL_API_KEY"] == "fc-keep-on-bad-manifest-0001"

            # Restore valid manifest and verify key_specs recovers cleanly without cache_clear.
            monkeypatch.setattr(web_manifest, "_MANIFEST_PATH", orig_manifest_path)
            web_manifest._load_manifest.cache_clear()
            web_manifest.get_web_providers.cache_clear()
            web_manifest._load_base_web_providers.cache_clear()
            recovered_names = {spec.name for spec in key_specs()}
            assert "TAVILY_API_KEY" in recovered_names
            assert "FIRECRAWL_API_KEY" in recovered_names
            assert key_specs.cache_info().currsize == 1
        finally:
            clear_config_cache()
            web_manifest._load_manifest.cache_clear()
            web_manifest.get_web_providers.cache_clear()
            web_manifest._load_base_web_providers.cache_clear()
            key_specs.cache_clear()

    def test_saved_fmp_credential_group_readable_when_plugin_not_bundled(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Any,
    ) -> None:
        """Saved FMP_API_KEY remains readable via get_credential_group('fmp') even when langalpha_market_data is absent from bundles."""
        import asyncio

        from ptc_agent.config import plugins as ptc_plugins
        from src.dalton.deployment_credentials import hooks as dc_hooks
        from src.dalton.deployment_credentials import router as dc_router

        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.delenv("FMP_API_KEY", raising=False)
        monkeypatch.setattr(setup_env, "_at_start", {})
        empty_bundles = tmp_path / "empty_plugins"
        empty_bundles.mkdir()
        monkeypatch.setattr(ptc_plugins, "BUNDLES_DIR", empty_bundles)
        monkeypatch.setattr(
            dc_router,
            "read_existing_cloud_computer_counts",
            create_autospec(
                dc_router.read_existing_cloud_computer_counts,
                return_value={"daytona": 0, "e2b": 0},
            ),
        )

        fmp_secret = "fmp-unbundled-saved-0007"
        fake_db = _FakeEncryptedStore(revision=4, rows={"FMP_API_KEY": fmp_secret})
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        client = _make_client()

        # Real snapshot load path (store.read_settings_snapshot -> allowed_db_setting_names -> commit)
        state = asyncio.run(dc_hooks.read_dalton_snapshot_state())
        dc_hooks.commit_dalton_snapshot(state)

        res = dc_snapshot.get_credential_group("fmp")
        assert res.source == "saved"
        assert res.ready is True
        assert res.values == {"FMP_API_KEY": fmp_secret}

        # Admin GET still hides FMP_API_KEY and PUT/test reject it because the plugin is absent.
        g_resp = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert g_resp.status_code == 200
        assert "FMP_API_KEY" not in {f["name"] for f in g_resp.json()["fields"]}

        p_resp = client.put(
            ENDPOINT,
            headers={"Authorization": "Bearer local-jwt"},
            json={"expected_revision": 4, "values": {"FMP_API_KEY": "fmp-rejected-0008"}},
        )
        assert p_resp.status_code == 422

        t_resp = client.post(
            f"{ENDPOINT}/test",
            headers={"Authorization": "Bearer local-jwt"},
            json={"target": "fmp", "expected_revision": 4},
        )
        assert t_resp.status_code == 422

    def test_fmp_field_follows_agent_config_mcp_server_enabled_switches(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Any,
    ) -> None:
        """FMP_API_KEY hides when price_data/fundamentals/macro are all enabled: false in real agent_config.yaml, and reappears when any is enabled."""
        import httpx
        from ptc_agent.config.file_utils import clear_config_cache
        from ptc_agent.core import mcp_registry
        from src.dalton.deployment_credentials import router as dc_router

        cfg_path = tmp_path / "agent_config.yaml"
        cfg_path.write_text(
            "sandbox:\n"
            "  provider: docker\n"
            "mcp:\n"
            "  servers:\n"
            "    - name: price_data\n"
            "      enabled: false\n"
            "    - name: fundamentals\n"
            "      enabled: false\n"
            "    - name: macro\n"
            "      enabled: false\n"
            "search_api: tavily\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("PTC_CONFIG_FILE", str(cfg_path))
        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        monkeypatch.delenv("FMP_API_KEY", raising=False)
        clear_config_cache()
        monkeypatch.setattr(setup_env, "_at_start", {})
        monkeypatch.setattr(
            dc_router,
            "read_existing_cloud_computer_counts",
            create_autospec(
                dc_router.read_existing_cloud_computer_counts,
                return_value={"daytona": 0, "e2b": 0},
            ),
        )

        def _fmp_probe_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            _ = (args, kwargs)
            return httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(200, json=[{"symbol": "AAPL"}])
                )
            )

        monkeypatch.setattr(
            dc_probes,
            "create_probe_http_client",
            create_autospec(_ORIG_CREATE_PROBE_HTTP_CLIENT, side_effect=_fmp_probe_client),
        )

        fmp_secret = "fmp-mcp-switch-0001"
        fake_db = _FakeEncryptedStore(revision=1, rows={"FMP_API_KEY": fmp_secret})
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(1, fake_db.rows))
        client = _make_client()

        try:
            for srv in ("price_data", "fundamentals", "macro"):
                assert mcp_registry.is_configured_mcp_server_enabled(srv) is False
            assert mcp_registry.is_configured_mcp_server_enabled("dalton_sec") is True

            g_off = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
            assert g_off.status_code == 200
            names_off = {f["name"] for f in g_off.json()["fields"]}
            assert "FMP_API_KEY" not in names_off
            assert "SEC_USER_AGENT" in names_off

            r_put_off = client.put(
                ENDPOINT,
                headers={"Authorization": "Bearer local-jwt"},
                json={"expected_revision": 1, "values": {"FMP_API_KEY": "fmp-blocked-0002"}},
            )
            assert r_put_off.status_code == 422
            assert r_put_off.json()["errors"] == [
                {"setting_name": "FMP_API_KEY", "reason": "owner_disabled"}
            ]

            r_test_off = client.post(
                f"{ENDPOINT}/test",
                headers={"Authorization": "Bearer local-jwt"},
                json={"target": "fmp", "expected_revision": 1},
            )
            assert r_test_off.status_code == 422
            assert r_test_off.json()["errors"] == [
                {"setting_name": "FMP_API_KEY", "reason": "owner_disabled"}
            ]

            # Runtime env export is NOT affected by mcp.servers switches: FMP_API_KEY stays exported.
            assert setup_env.effective_values(fake_db.rows)["FMP_API_KEY"] == fmp_secret

            # Re-enable one FMP-consuming server (macro): FMP_API_KEY reappears and probes cleanly.
            cfg_path.write_text(
                "sandbox:\n"
                "  provider: docker\n"
                "mcp:\n"
                "  servers:\n"
                "    - name: price_data\n"
                "      enabled: false\n"
                "    - name: fundamentals\n"
                "      enabled: false\n"
                "    - name: macro\n"
                "      enabled: true\n"
                "search_api: tavily\n",
                encoding="utf-8",
            )
            clear_config_cache()
            assert mcp_registry.is_configured_mcp_server_enabled("macro") is True

            g_on = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
            assert g_on.status_code == 200
            assert "FMP_API_KEY" in {f["name"] for f in g_on.json()["fields"]}

            r_test_on = client.post(
                f"{ENDPOINT}/test",
                headers={"Authorization": "Bearer local-jwt"},
                json={"target": "fmp", "expected_revision": 1},
            )
            assert r_test_on.status_code == 200
            assert r_test_on.json()["verdict"] == "valid"
        finally:
            clear_config_cache()

    def test_firecrawl_stays_pooled_when_removed_from_web_manifest_and_hides_when_plugin_disabled(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Any,
    ) -> None:
        """Removing firecrawl from web_providers never degrades FIRECRAWL_API_KEY to a scalar row."""
        import httpx
        from ptc_agent.config import plugins as ptc_plugins
        from ptc_agent.config.file_utils import clear_config_cache
        from src.dalton.deployment_credentials import router as dc_router
        from src.tools.web import manifest as web_manifest

        orig_active = dict(web_manifest.get_web_providers())
        orig_base = dict(web_manifest._load_base_web_providers())
        no_firecrawl_active = {k: v for k, v in orig_active.items() if k != "firecrawl"}
        no_firecrawl_base = {k: v for k, v in orig_base.items() if k != "firecrawl"}

        monkeypatch.setattr(
            web_manifest,
            "get_web_providers",
            create_autospec(web_manifest.get_web_providers, return_value=no_firecrawl_active),
        )
        monkeypatch.setattr(
            web_manifest,
            "_load_base_web_providers",
            create_autospec(web_manifest._load_base_web_providers, return_value=no_firecrawl_base),
        )

        cfg_path = tmp_path / "agent_config.yaml"
        cfg_path.write_text(
            "sandbox:\n"
            "  provider: docker\n"
            "mcp:\n"
            "  servers:\n"
            "    - name: firecrawl\n"
            "      enabled: true\n"
            "search_api: tavily\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("PTC_CONFIG_FILE", str(cfg_path))
        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        for key in ("FIRECRAWL_API_KEY", "FIRECRAWL_API_KEY_2"):
            monkeypatch.delenv(key, raising=False)
        clear_config_cache()
        key_specs.cache_clear()
        monkeypatch.setattr(setup_env, "_at_start", {})
        monkeypatch.setattr(
            setup_apply,
            "refresh",
            create_autospec(_ORIG_SETUP_REFRESH, return_value=True),
        )
        monkeypatch.setattr(
            setup_follow,
            "publish_changed",
            create_autospec(_ORIG_PUBLISH_CHANGED, return_value=None),
        )
        monkeypatch.setattr(
            dc_router,
            "read_existing_cloud_computer_counts",
            create_autospec(
                dc_router.read_existing_cloud_computer_counts,
                return_value={"daytona": 0, "e2b": 0},
            ),
        )

        def _fc_probe_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            _ = (args, kwargs)
            return httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda req: httpx.Response(200, json={"success": True})
                )
            )

        monkeypatch.setattr(
            dc_probes,
            "create_probe_http_client",
            create_autospec(_ORIG_CREATE_PROBE_HTTP_CLIENT, side_effect=_fc_probe_client),
        )

        fake_db = _FakeEncryptedStore(
            revision=2,
            rows={
                "FIRECRAWL_API_KEY": "fc-plugin-slot1-0001",
                "FIRECRAWL_API_KEY_2": "fc-plugin-slot2-0002",
            },
        )
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(2, fake_db.rows))
        client = _make_client()

        try:
            # 1. Web manifest omits firecrawl, plugin MCP server enabled -> renders as pooled secret_list row.
            g_plugin_on = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
            assert g_plugin_on.status_code == 200
            fields_on = {f["name"]: f for f in g_plugin_on.json()["fields"]}
            assert "FIRECRAWL_API_KEY" in fields_on
            fc_field = fields_on["FIRECRAWL_API_KEY"]
            assert fc_field["input_kind"] == "secret_list"
            assert fc_field["credential_group"] == "firecrawl_keys"
            assert fc_field["test_kind"] == "firecrawl_keys"
            assert fc_field["slot_count"] == 2
            assert fc_field["owner"] == {"kind": "plugin", "plugins": ["firecrawl"]}

            # Scalar PUT stays rejected; key_pools PUT and firecrawl_keys probe continue to work.
            r_scalar = client.put(
                ENDPOINT,
                headers={"Authorization": "Bearer local-jwt"},
                json={"expected_revision": 2, "values": {"FIRECRAWL_API_KEY": "fc-scalar-nope"}},
            )
            assert r_scalar.status_code == 422
            assert r_scalar.json()["errors"] == [
                {"setting_name": "FIRECRAWL_API_KEY", "reason": "use_key_pools_field"}
            ]

            r_pool = client.put(
                ENDPOINT,
                headers={"Authorization": "Bearer local-jwt"},
                json={
                    "expected_revision": 2,
                    "key_pools": {"firecrawl_keys": [{"value": "fc-updated-slot1-0003"}]},
                },
            )
            assert r_pool.status_code == 200
            assert fake_db.rows["FIRECRAWL_API_KEY"] == "fc-updated-slot1-0003"

            r_probe = client.post(
                f"{ENDPOINT}/test",
                headers={"Authorization": "Bearer local-jwt"},
                json={"target": "firecrawl_keys", "slot": 1, "expected_revision": 3},
            )
            assert r_probe.status_code == 200
            assert r_probe.json()["verdict"] == "valid"

            # 2. Web manifest omits firecrawl AND plugin MCP server is disabled -> row hides.
            cfg_path.write_text(
                "sandbox:\n"
                "  provider: docker\n"
                "mcp:\n"
                "  servers:\n"
                "    - name: firecrawl\n"
                "      enabled: false\n"
                "search_api: tavily\n",
                encoding="utf-8",
            )
            clear_config_cache()
            g_plugin_off = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
            assert g_plugin_off.status_code == 200
            assert "FIRECRAWL_API_KEY" not in {f["name"] for f in g_plugin_off.json()["fields"]}

            r_pool_off = client.put(
                ENDPOINT,
                headers={"Authorization": "Bearer local-jwt"},
                json={
                    "expected_revision": 3,
                    "key_pools": {"firecrawl_keys": []},
                },
            )
            assert r_pool_off.status_code == 422
            assert r_pool_off.json()["errors"] == [
                {"setting_name": "FIRECRAWL_API_KEY", "reason": "owner_disabled"}
            ]
            assert fake_db.rows["FIRECRAWL_API_KEY"] == "fc-updated-slot1-0003"

            # 3. Neither web manifest nor plugins declare firecrawl -> row hides and PUT cannot clear saved slots.
            orig_bps = ptc_plugins.bundled_deployment_blueprints(include_disabled=True)
            bps_without_fc = tuple(b for b in orig_bps if b.plugin_name != "firecrawl")
            monkeypatch.setattr(
                ptc_plugins,
                "bundled_deployment_blueprints",
                create_autospec(
                    ptc_plugins.bundled_deployment_blueprints,
                    return_value=bps_without_fc,
                ),
            )
            g_neither = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
            assert g_neither.status_code == 200
            assert "FIRECRAWL_API_KEY" not in {f["name"] for f in g_neither.json()["fields"]}

            r_clear_neither = client.put(
                ENDPOINT,
                headers={"Authorization": "Bearer local-jwt"},
                json={
                    "expected_revision": 3,
                    "key_pools": {"firecrawl_keys": []},
                },
            )
            assert r_clear_neither.status_code == 422
            assert r_clear_neither.json()["errors"] == [
                {"setting_name": "FIRECRAWL_API_KEY", "reason": "owner_disabled"}
            ]
            assert fake_db.rows["FIRECRAWL_API_KEY"] == "fc-updated-slot1-0003"
        finally:
            clear_config_cache()
            key_specs.cache_clear()

    def test_get_field_specs_reads_plugin_manifests_once_via_single_entry_point(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """One get_field_specs() generation reads bundled_deployment_blueprints only once and has no dual scan path."""
        from ptc_agent.config import plugins as ptc_plugins
        from src.dalton.profile import DeploymentProfile

        assert not hasattr(dc_catalog, "_is_plugins_bundles_overridden")

        orig_fn = ptc_plugins.bundled_deployment_blueprints
        spy = create_autospec(orig_fn, side_effect=orig_fn)
        monkeypatch.setattr(ptc_plugins, "bundled_deployment_blueprints", spy)

        specs = dc_catalog.get_field_specs(
            profile=DeploymentProfile.CORE,
            only_enabled=True,
        )
        assert spy.call_count == 1
        names = {s.name for s in specs}
        assert "FMP_API_KEY" in names
        assert "SEC_USER_AGENT" in names

        # Replacing the single entry point also drives owner filtering cleanly.
        only_sec = tuple(
            entry for entry in orig_fn(include_disabled=True) if entry.plugin_name == "dalton-sec"
        )
        single_stub = create_autospec(orig_fn, return_value=only_sec)
        monkeypatch.setattr(ptc_plugins, "bundled_deployment_blueprints", single_stub)

        filtered = dc_catalog.get_field_specs(
            profile=DeploymentProfile.CORE,
            only_enabled=True,
        )
        assert single_stub.call_count == 1
        filtered_names = {s.name for s in filtered}
        assert "SEC_USER_AGENT" in filtered_names
        assert "FMP_API_KEY" not in filtered_names

    def test_full_get_endpoint_reads_plugin_manifests_once(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """One full GET /api/v1/dalton/deployment-settings request reads bundled_deployment_blueprints only once."""
        from ptc_agent.config import plugins as ptc_plugins
        from src.dalton.deployment_credentials import router as dc_router

        monkeypatch.setenv("DALTON_PROFILE", "core")
        monkeypatch.setenv("DALTON_AUTH_MODE", "local")
        key_specs.cache_clear()
        monkeypatch.setattr(setup_env, "_at_start", {})
        monkeypatch.setattr(
            dc_router,
            "read_existing_cloud_computer_counts",
            create_autospec(
                dc_router.read_existing_cloud_computer_counts,
                return_value={"daytona": 0, "e2b": 0},
            ),
        )
        fake_db = _FakeEncryptedStore(
            revision=1,
            rows={"FMP_API_KEY": "fmp-get-once-0001", "SEC_USER_AGENT": "Acme research@acme.org"},
        )
        monkeypatch.setattr(dc_store, "get_db_connection", fake_db.make_get_db_connection())
        _patch_local_admin(monkeypatch)
        dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(1, fake_db.rows))
        client = _make_client()

        orig_fn = ptc_plugins.bundled_deployment_blueprints
        spy = create_autospec(orig_fn, side_effect=orig_fn)
        monkeypatch.setattr(ptc_plugins, "bundled_deployment_blueprints", spy)

        resp = client.get(ENDPOINT, headers={"Authorization": "Bearer local-jwt"})
        assert resp.status_code == 200
        assert spy.call_count == 1
        by_name = {f["name"]: f for f in resp.json()["fields"]}
        assert by_name["FMP_API_KEY"]["owner_enabled"] is True
        assert by_name["SEC_USER_AGENT"]["owner_enabled"] is True



