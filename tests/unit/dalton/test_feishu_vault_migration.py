"""Unit tests for Dalton d068 Feishu Vault -> deployment_settings idempotent migration (§5.3)."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.dalton.app.router import router as dalton_router
from src.dalton.deployment_credentials.feishu_migration import (
    MIGRATION_D068_ACTOR,
    migrate_feishu_vault_credentials,
)
from src.dalton.deployment_credentials.snapshot import (
    build_snapshot,
    reset_active_snapshot_for_test,
    set_active_snapshot,
)
from src.dalton.deployment_credentials.store import _secret_fingerprint
from src.dalton.migrations.versions import d068_feishu_vault_migration as d068
from src.dalton.channels.feishu import membership as feishu_membership
from src.server.services.setup_settings import environment as setup_env

FAKE_ENC_KEY = "test-enc-key-not-real-d068-0001"
FAKE_APP_ID = "cli_d068_migrated_app_id"
FAKE_APP_SECRET = "test-secret-not-real-d068-feishu-0002"
SERVICE_TOKEN = "test-internal-service-token-d068-0123456789"


class _FakeResult:
    def __init__(self, rows: list[tuple[Any, ...]], rowcount: int | None = None) -> None:
        self._rows = list(rows)
        self.rowcount = len(self._rows) if rowcount is None else rowcount

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[tuple[Any, ...]]:
        return list(self._rows)


class _FakeMigrationConn:
    """In-memory fake SQLAlchemy sync connection exercising d068 SQL statements."""

    def __init__(
        self,
        *,
        revision: int = 0,
        deployment_rows: dict[str, tuple[str, str]] | None = None,
        vault_rows: dict[tuple[str, str], tuple[Any, str]] | None = None,
        holder_user_id: str | None = None,
        admin_users: list[str] | None = None,
        missing_tables: set[str] | None = None,
        fail_on_insert_deployment: bool = False,
    ) -> None:
        self.revision = revision
        self.meta_updated_by: str | None = None
        # name -> (plaintext, enc_key)
        self.deployment_rows: dict[str, tuple[str, str]] = dict(deployment_rows or {})
        # (user_id, name) -> (plaintext_or_bytes_or_memoryview, enc_key)
        self.vault_rows: dict[tuple[str, str], tuple[Any, str]] = dict(vault_rows or {})
        self.holder_user_id = holder_user_id
        self.admin_users = list(admin_users or [])
        self.missing_tables = set(missing_tables or ())
        self.fail_on_insert_deployment = fail_on_insert_deployment
        self.audit_rows: list[dict[str, Any]] = []
        self.advisory_locks: list[str] = []
        self.nested_rollbacks = 0
        self.vault_decrypt_queries = 0

    @contextmanager
    def begin_nested(self):
        try:
            yield
        except Exception:
            self.nested_rollbacks += 1
            raise

    def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _FakeResult:
        sql = " ".join(str(statement).split())
        p = params or {}

        if sql.startswith("SELECT to_regclass("):
            tbl = str(p["name"]).removeprefix("public.")
            return _FakeResult([(None if tbl in self.missing_tables else tbl,)])

        if "pg_advisory_xact_lock" in sql:
            self.advisory_locks.append(str(p["lock_key"]))
            return _FakeResult([(None,)])

        if sql.startswith("INSERT INTO dalton_deployment_settings_meta"):
            return _FakeResult([], rowcount=0)

        if "FROM dalton_deployment_settings_meta WHERE singleton = TRUE FOR UPDATE" in sql:
            return _FakeResult([(self.revision,)])

        if sql.startswith("SELECT name FROM deployment_settings WHERE name IN"):
            wanted = {p["k_id"], p["k_secret"]}
            hits = [(name,) for name in sorted(self.deployment_rows) if name in wanted]
            return _FakeResult(hits)

        if "FROM dalton_roster_import_state" in sql:
            return _FakeResult([(False,)])

        if "FROM dalton_credential_holder h JOIN dalton_user_roles r" in sql:
            if self.holder_user_id and self.holder_user_id in self.admin_users:
                return _FakeResult([(self.holder_user_id,)])
            return _FakeResult([])

        if "SELECT user_id FROM dalton_user_roles WHERE tier = 'admin'" in sql:
            if self.admin_users:
                return _FakeResult([(self.admin_users[0],)])
            return _FakeResult([])

        if sql.startswith("SELECT name FROM user_vault_secrets WHERE user_id = :user_id AND name IN"):
            wanted = {p["k_id"], p["k_secret"]}
            hits = [
                (name,)
                for (uid, name) in sorted(self.vault_rows)
                if uid == p["user_id"] and name in wanted
            ]
            return _FakeResult(hits)

        if "SELECT name, pgp_sym_decrypt(value, :enc_key) AS plaintext FROM user_vault_secrets" in sql:
            self.vault_decrypt_queries += 1
            wanted = {p["k_id"], p["k_secret"]}
            rows: list[tuple[Any, ...]] = []
            for (uid, name), (plaintext, stored_key) in sorted(self.vault_rows.items()):
                if uid != p["user_id"] or name not in wanted:
                    continue
                if stored_key != p["enc_key"]:
                    raise RuntimeError("wrong encryption key / corrupt pgp ciphertext")
                rows.append((name, plaintext))
            return _FakeResult(rows)

        if sql.startswith("INSERT INTO deployment_settings"):
            if self.fail_on_insert_deployment:
                raise ValueError(
                    f"DBAPIError [parameters: plaintext={p['plaintext']!r}, enc_key={p['enc_key']!r}]"
                )
            name = str(p["name"])
            if name in self.deployment_rows:
                return _FakeResult([], rowcount=0)
            self.deployment_rows[name] = (str(p["plaintext"]), str(p["enc_key"]))
            return _FakeResult([], rowcount=1)

        if sql.startswith("UPDATE dalton_deployment_settings_meta"):
            self.revision = int(p["revision"])
            self.meta_updated_by = str(p["actor"])
            return _FakeResult([], rowcount=1)

        if sql.startswith("INSERT INTO dalton_deployment_settings_audit"):
            self.audit_rows.append(
                {
                    "revision": int(p["revision"]),
                    "actor_user_id": str(p["actor"]),
                    "setting_name": str(p["name"]),
                    "action": "set",
                    "previous_source": "unset",
                    "value_fingerprint": p["fingerprint"],
                    "client_ip": None,
                }
            )
            return _FakeResult([], rowcount=1)

        raise AssertionError(f"Unexpected SQL in d068 fake connection: {sql}")


def test_d068_revision_chain_and_downgrade_noop() -> None:
    assert d068.revision == "d068"
    assert d068.down_revision == "d067"
    assert d068.downgrade() is None


def test_d068_empty_db_and_missing_prerequisites_skip_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
    monkeypatch.delenv("DALTON_PM_USER_IDS", raising=False)
    monkeypatch.delenv("BYOK_ENCRYPTION_KEY", raising=False)

    # 1. Missing encryption key on empty DB / no owner / empty Vault / half-pair -> skips cleanly
    conn_no_key_empty = _FakeMigrationConn(revision=0)
    res_no_key_empty = migrate_feishu_vault_credentials(conn_no_key_empty)
    assert res_no_key_empty.migrated is False
    assert res_no_key_empty.reason == "owner_unconfigured"
    assert conn_no_key_empty.revision == 0
    assert conn_no_key_empty.deployment_rows == {}
    assert conn_no_key_empty.audit_rows == []

    conn_no_key_no_vault = _FakeMigrationConn(revision=0)
    res_no_key_no_vault = migrate_feishu_vault_credentials(
        conn_no_key_no_vault, pm_user_ids=["pm-1"]
    )
    assert res_no_key_no_vault.migrated is False
    assert res_no_key_no_vault.reason == "vault_credentials_missing_or_invalid"
    assert conn_no_key_no_vault.revision == 0

    conn_no_key_half = _FakeMigrationConn(
        revision=0,
        vault_rows={("pm-1", "DALTON_FEISHU_APP_ID"): (FAKE_APP_ID, FAKE_ENC_KEY)},
    )
    res_no_key_half = migrate_feishu_vault_credentials(
        conn_no_key_half, pm_user_ids=["pm-1"]
    )
    assert res_no_key_half.migrated is False
    assert res_no_key_half.reason == "vault_credentials_missing_or_invalid"
    assert conn_no_key_half.revision == 0

    # 2. Empty DB with no primary admin -> skips
    conn_empty = _FakeMigrationConn(revision=0)
    res_empty = migrate_feishu_vault_credentials(
        conn_empty, enc_key=FAKE_ENC_KEY, pm_user_ids=[]
    )
    assert res_empty.migrated is False
    assert res_empty.reason == "owner_unconfigured"
    assert conn_empty.revision == 0
    assert conn_empty.audit_rows == []

    # 3. Half-configured or invalid Vault credentials -> skips
    conn_half = _FakeMigrationConn(
        revision=2,
        vault_rows={("pm-1", "DALTON_FEISHU_APP_ID"): (FAKE_APP_ID, FAKE_ENC_KEY)},
    )
    res_half = migrate_feishu_vault_credentials(
        conn_half, enc_key=FAKE_ENC_KEY, pm_user_ids=["pm-1"]
    )
    assert res_half.migrated is False
    assert res_half.reason == "vault_credentials_missing_or_invalid"
    assert conn_half.revision == 2
    assert conn_half.deployment_rows == {}

    conn_bad = _FakeMigrationConn(
        revision=2,
        vault_rows={
            ("pm-1", "DALTON_FEISHU_APP_ID"): (FAKE_APP_ID, FAKE_ENC_KEY),
            ("pm-1", "DALTON_FEISHU_APP_SECRET"): ("bad secret with space", FAKE_ENC_KEY),
        },
    )
    res_bad = migrate_feishu_vault_credentials(
        conn_bad, enc_key=FAKE_ENC_KEY, pm_user_ids=["pm-1"]
    )
    assert res_bad.migrated is False
    assert res_bad.reason == "vault_credentials_missing_or_invalid"
    assert conn_bad.deployment_rows == {}

    # 4. Corrupt Vault ciphertext rolls back nested SAVEPOINT and skips cleanly
    conn_corrupt = _FakeMigrationConn(
        revision=2,
        vault_rows={
            ("pm-1", "DALTON_FEISHU_APP_ID"): (FAKE_APP_ID, "different-key"),
            ("pm-1", "DALTON_FEISHU_APP_SECRET"): (FAKE_APP_SECRET, "different-key"),
        },
    )
    res_corrupt = migrate_feishu_vault_credentials(
        conn_corrupt, enc_key=FAKE_ENC_KEY, pm_user_ids=["pm-1"]
    )
    assert res_corrupt.migrated is False
    assert res_corrupt.reason == "vault_decrypt_failed"
    assert conn_corrupt.nested_rollbacks == 1
    assert conn_corrupt.deployment_rows == {}


def test_d068_migrates_idempotently_preserves_vault_and_writes_audit() -> None:
    vault_rows = {
        ("pm-1", "DALTON_FEISHU_APP_ID"): (FAKE_APP_ID, FAKE_ENC_KEY),
        ("pm-1", "DALTON_FEISHU_APP_SECRET"): (FAKE_APP_SECRET, FAKE_ENC_KEY),
        ("pm-1", "OTHER_SECRET"): ("keep-me", FAKE_ENC_KEY),
    }
    conn = _FakeMigrationConn(revision=4, vault_rows=vault_rows)

    res1 = migrate_feishu_vault_credentials(
        conn, enc_key=FAKE_ENC_KEY, pm_user_ids=["pm-1"], local_auth=False
    )
    assert res1.migrated is True
    assert res1.reason == "migrated"
    assert res1.revision == 5
    assert conn.advisory_locks == ["dalton_deployment_settings"]
    assert conn.revision == 5
    assert conn.meta_updated_by == MIGRATION_D068_ACTOR
    assert conn.deployment_rows == {
        "DALTON_FEISHU_APP_ID": (FAKE_APP_ID, FAKE_ENC_KEY),
        "DALTON_FEISHU_APP_SECRET": (FAKE_APP_SECRET, FAKE_ENC_KEY),
    }
    # Original user_vault_secrets rows remain untouched for lossless rollback.
    assert conn.vault_rows == vault_rows

    # Audit log has exactly two 'set' entries and never records raw secret.
    assert len(conn.audit_rows) == 2
    by_name = {row["setting_name"]: row for row in conn.audit_rows}
    assert by_name["DALTON_FEISHU_APP_ID"]["actor_user_id"] == MIGRATION_D068_ACTOR
    assert by_name["DALTON_FEISHU_APP_ID"]["action"] == "set"
    assert by_name["DALTON_FEISHU_APP_ID"]["previous_source"] == "unset"
    assert by_name["DALTON_FEISHU_APP_ID"]["value_fingerprint"] == FAKE_APP_ID
    assert by_name["DALTON_FEISHU_APP_SECRET"]["actor_user_id"] == MIGRATION_D068_ACTOR
    assert by_name["DALTON_FEISHU_APP_SECRET"]["action"] == "set"
    assert by_name["DALTON_FEISHU_APP_SECRET"]["value_fingerprint"] == _secret_fingerprint(
        FAKE_ENC_KEY, FAKE_APP_SECRET
    )
    assert FAKE_APP_SECRET not in str(conn.audit_rows)

    # Re-running is strictly idempotent: no second write, no revision bump, no extra audit rows.
    res2 = migrate_feishu_vault_credentials(
        conn, enc_key=FAKE_ENC_KEY, pm_user_ids=["pm-1"], local_auth=False
    )
    assert res2.migrated is False
    assert res2.reason == "already_present"
    assert res2.revision == 5
    assert conn.revision == 5
    assert len(conn.audit_rows) == 2


def test_d068_fails_when_vault_has_pair_but_encryption_key_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
    monkeypatch.delenv("BYOK_ENCRYPTION_KEY", raising=False)

    conn = _FakeMigrationConn(
        revision=3,
        holder_user_id="pm-1",
        admin_users=["pm-1"],
        vault_rows={
            ("pm-1", "DALTON_FEISHU_APP_ID"): (FAKE_APP_ID, FAKE_ENC_KEY),
            ("pm-1", "DALTON_FEISHU_APP_SECRET"): (FAKE_APP_SECRET, FAKE_ENC_KEY),
        },
    )
    with pytest.raises(RuntimeError, match="BYOK_ENCRYPTION_KEY"):
        migrate_feishu_vault_credentials(conn)
    assert conn.revision == 3
    assert conn.deployment_rows == {}
    assert conn.audit_rows == []


def test_d068_non_local_auth_does_not_fallback_to_local_admin_tables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In Step 2, supabase mode reads unified DB admin tables (dalton_credential_holder / dalton_user_roles)."""
    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
    monkeypatch.delenv("DALTON_PM_USER_IDS", raising=False)

    conn = _FakeMigrationConn(
        revision=0,
        holder_user_id="local-holder-admin",
        admin_users=["local-holder-admin"],
        vault_rows={
            ("local-holder-admin", "DALTON_FEISHU_APP_ID"): (FAKE_APP_ID, FAKE_ENC_KEY),
            ("local-holder-admin", "DALTON_FEISHU_APP_SECRET"): (
                FAKE_APP_SECRET,
                FAKE_ENC_KEY,
            ),
        },
    )
    res = migrate_feishu_vault_credentials(conn, enc_key=FAKE_ENC_KEY)
    assert res.migrated is True
    assert res.reason == "migrated"
    assert conn.deployment_rows["DALTON_FEISHU_APP_ID"][0] == FAKE_APP_ID


def test_d068_single_query_decrypt_decodes_bytes_and_memoryview() -> None:
    conn = _FakeMigrationConn(
        revision=1,
        vault_rows={
            ("pm-1", "DALTON_FEISHU_APP_ID"): (FAKE_APP_ID.encode("utf-8"), FAKE_ENC_KEY),
            ("pm-1", "DALTON_FEISHU_APP_SECRET"): (
                memoryview(FAKE_APP_SECRET.encode("utf-8")),
                FAKE_ENC_KEY,
            ),
        },
    )
    res = migrate_feishu_vault_credentials(
        conn, enc_key=FAKE_ENC_KEY, pm_user_ids=["pm-1"], local_auth=False
    )
    assert res.migrated is True
    assert res.revision == 2
    # Both keys must be read together in a single SQL statement.
    assert conn.vault_decrypt_queries == 1
    assert conn.deployment_rows == {
        "DALTON_FEISHU_APP_ID": (FAKE_APP_ID, FAKE_ENC_KEY),
        "DALTON_FEISHU_APP_SECRET": (FAKE_APP_SECRET, FAKE_ENC_KEY),
    }


def test_d068_write_error_raises_sanitized_error_without_secrets() -> None:
    conn = _FakeMigrationConn(
        revision=1,
        vault_rows={
            ("pm-1", "DALTON_FEISHU_APP_ID"): (FAKE_APP_ID, FAKE_ENC_KEY),
            ("pm-1", "DALTON_FEISHU_APP_SECRET"): (FAKE_APP_SECRET, FAKE_ENC_KEY),
        },
        fail_on_insert_deployment=True,
    )
    with pytest.raises(RuntimeError) as exc_info:
        migrate_feishu_vault_credentials(
            conn, enc_key=FAKE_ENC_KEY, pm_user_ids=["pm-1"], local_auth=False
        )
    err = exc_info.value
    msg = str(err)
    assert "step=insert_deployment_settings" in msg
    assert "ValueError" in msg
    assert err.__cause__ is None
    assert err.__suppress_context__ is True
    assert FAKE_APP_ID not in msg
    assert FAKE_APP_SECRET not in msg
    assert FAKE_ENC_KEY not in msg


def test_d068_local_auth_resolves_credential_holder_or_earliest_admin() -> None:
    conn_holder = _FakeMigrationConn(
        revision=0,
        holder_user_id="local-holder-admin",
        admin_users=["local-admin-1", "local-holder-admin"],
        vault_rows={
            ("local-holder-admin", "DALTON_FEISHU_APP_ID"): (FAKE_APP_ID, FAKE_ENC_KEY),
            ("local-holder-admin", "DALTON_FEISHU_APP_SECRET"): (
                FAKE_APP_SECRET,
                FAKE_ENC_KEY,
            ),
        },
    )
    res = migrate_feishu_vault_credentials(
        conn_holder, enc_key=FAKE_ENC_KEY, pm_user_ids=["ignored-pm"], local_auth=True
    )
    assert res.migrated is True
    assert res.revision == 1
    assert conn_holder.deployment_rows["DALTON_FEISHU_APP_ID"][0] == FAKE_APP_ID


@pytest.mark.asyncio
async def test_post_migration_report_delivery_and_legacy_feishu_endpoint_read_saved_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("DALTON_PROFILE", "everflow")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", SERVICE_TOKEN)
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "true")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "true")
    monkeypatch.delenv("DALTON_FEISHU_APP_ID", raising=False)
    monkeypatch.delenv("DALTON_FEISHU_APP_SECRET", raising=False)
    monkeypatch.setattr(setup_env, "_at_start", {})
    reset_active_snapshot_for_test()
    feishu_membership.clear_feishu_tenant_token_cache()

    try:
        set_active_snapshot(
            build_snapshot(
                5,
                {
                    "DALTON_FEISHU_APP_ID": FAKE_APP_ID,
                    "DALTON_FEISHU_APP_SECRET": FAKE_APP_SECRET,
                },
            )
        )

        # 1. Legacy gateway compatibility endpoint POST .../feishu-credentials returns 200
        app = FastAPI()
        app.include_router(dalton_router)
        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/dalton/channels/internal/data-task-notifications/feishu-credentials",
                headers={"X-Service-Token": SERVICE_TOKEN},
                json={},
            )
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-store"
        assert resp.json() == {
            "credentials": {
                "DALTON_FEISHU_APP_ID": FAKE_APP_ID,
                "DALTON_FEISHU_APP_SECRET": FAKE_APP_SECRET,
            }
        }

        # 2. report_delivery.py uses resolve_feishu_app_credentials() by default (no Vault call)
        client_mock = create_autospec(httpx.AsyncClient, instance=True)
        client_mock.__aenter__.return_value = client_mock
        client_mock.__aexit__.return_value = False
        tok_resp = create_autospec(httpx.Response, instance=True)
        tok_resp.status_code = 200
        tok_resp.json.return_value = {"code": 0, "tenant_access_token": "t-d068-tok"}
        mem_resp = create_autospec(httpx.Response, instance=True)
        mem_resp.status_code = 200
        mem_resp.json.return_value = {
            "code": 0,
            "data": {"has_more": False, "items": [{"member_id": "ou_member_d068"}]},
        }
        client_mock.post.return_value = tok_resp
        client_mock.get.return_value = mem_resp

        ok, err = await feishu_membership.verify_feishu_chat_member(
            "oc_group_d068",
            "ou_member_d068",
            http_client_factory=lambda **_kw: client_mock,
            use_token_cache=False,
        )
        assert ok is True
        assert err is None
        assert client_mock.post.call_args.kwargs["json"]["app_id"] == FAKE_APP_ID
        assert client_mock.post.call_args.kwargs["json"]["app_secret"] == FAKE_APP_SECRET

        # 3. When unset in snapshot, legacy endpoint returns 503 vault_credentials_missing
        set_active_snapshot(build_snapshot(6, {}))
        with TestClient(app) as client:
            resp_missing = client.post(
                "/api/v1/dalton/channels/internal/data-task-notifications/feishu-credentials",
                headers={"X-Service-Token": SERVICE_TOKEN},
                json={},
            )
        assert resp_missing.status_code == 503
        assert resp_missing.json()["code"] == "vault_credentials_missing"
    finally:
        reset_active_snapshot_for_test()
        feishu_membership.clear_feishu_tenant_token_cache()
