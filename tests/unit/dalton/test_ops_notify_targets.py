"""Unit tests for global ops notify targets storage, validation, and endpoints."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
from typing import Any
from unittest.mock import create_autospec

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import psycopg
from psycopg.errors import ExternalRoutineInvocationException
import pytest

from src.dalton import ops_notify_targets as mod
from src.dalton.app.router import router as dalton_router
from src.server.auth.jwt_bearer import AuthInfo
from src.dalton.deployment_credentials.store import (
    DeploymentSettingConflictError,
    DeploymentSettingValidationError,
)
from src.server.services.setup_settings import follow as setup_follow

_ADMIN_UID = "00000000-0000-0000-0000-000000000001"
_MEMBER_UID = "00000000-0000-0000-0000-000000000002"
_SVC_TOKEN = "0123456789abcdef0123456789abcdef_service_token"


class _FakeDeploymentSettingsStore:
    """In-memory backing state driven by autospecced psycopg connection/cursor."""

    def __init__(
        self,
        *,
        revision: int = 0,
        saved_targets: list[str] | None = None,
        chat_bindings: list[dict[str, Any]] | None = None,
        identities: list[dict[str, Any]] | None = None,
        weixin_accounts: list[dict[str, Any]] | None = None,
        fail_decrypt: bool = False,
    ) -> None:
        self.revision = revision
        self.fail_decrypt = fail_decrypt
        self.rows: dict[str, tuple[str, datetime]] = {}
        if saved_targets is not None:
            self.rows[mod.OPS_NOTIFY_TARGETS_SETTING_KEY] = (
                json.dumps(saved_targets, separators=(",", ":")),
                datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc),
            )
        self.audit: list[dict[str, Any]] = []
        self.chat_bindings = list(chat_bindings or [])
        self.identities = list(identities or [])
        self.weixin_accounts = list(weixin_accounts or [])
        self.deleted_names: list[str] = []

    def make_conn(self) -> psycopg.AsyncConnection[Any]:
        conn = create_autospec(psycopg.AsyncConnection, instance=True)
        cur = create_autospec(psycopg.AsyncCursor, instance=True)
        state: dict[str, Any] = {"row": None, "rows": []}

        async def _execute(sql: str, params: Any = None) -> None:
            norm = " ".join(str(sql).split())
            state["row"] = None
            state["rows"] = []
            if norm.startswith("SET TRANSACTION") or "pg_advisory_xact_lock" in norm:
                return
            if "SELECT revision FROM dalton_deployment_settings_meta" in norm:
                state["row"] = (self.revision,)
                return
            if "INSERT INTO dalton_deployment_settings_meta" in norm:
                return
            if "SELECT 1 FROM deployment_settings WHERE name = %s" in norm:
                name = params[0]
                state["row"] = (1,) if name in self.rows else None
                return
            if "SELECT pgp_sym_decrypt(value, %s) AS plaintext, updated_at FROM deployment_settings" in norm:
                if self.fail_decrypt:
                    raise ExternalRoutineInvocationException("Wrong key or corrupt data")
                name = params[1]
                entry = self.rows.get(name)
                state["row"] = (entry[0], entry[1]) if entry is not None else None
                return
            if "SELECT pgp_sym_decrypt(value, %s) AS plaintext FROM deployment_settings" in norm:
                name = params[1]
                entry = self.rows.get(name)
                state["row"] = (entry[0],) if entry is not None else None
                return
            if "INSERT INTO deployment_settings (name, value, updated_at)" in norm:
                name, plaintext, _enc_key = params
                self.rows[name] = (
                    plaintext,
                    datetime(2026, 12, 4, 10, 5, tzinfo=timezone.utc),
                )
                return
            if "DELETE FROM deployment_settings WHERE name = %s" in norm:
                name = params[0]
                self.rows.pop(name, None)
                self.deleted_names.append(name)
                return
            if "UPDATE dalton_deployment_settings_meta" in norm:
                self.revision = int(params[0])
                return
            if "INSERT INTO dalton_deployment_settings_audit" in norm:
                (
                    revision,
                    actor_user_id,
                    setting_name,
                    action,
                    previous_source,
                    value_fingerprint,
                    client_ip,
                ) = params
                self.audit.append(
                    {
                        "revision": revision,
                        "actor_user_id": actor_user_id,
                        "setting_name": setting_name,
                        "action": action,
                        "previous_source": previous_source,
                        "value_fingerprint": value_fingerprint,
                        "client_ip": client_ip,
                    }
                )
                return
            if "FROM dalton_channel_chat_bindings" in norm:
                state["rows"] = list(self.chat_bindings)
                return
            if "FROM dalton_channel_identities" in norm:
                uid = params[0]
                state["rows"] = [r for r in self.identities if r.get("user_id") == uid]
                return
            if "FROM dalton_channel_weixin_accounts" in norm:
                uid = params[0]
                state["rows"] = [
                    r
                    for r in self.weixin_accounts
                    if r.get("user_id") == uid and r.get("status") == "active"
                ]
                return
            raise AssertionError(f"Unexpected SQL in test fake: {norm}")

        cur.execute.side_effect = _execute
        cur.fetchone.side_effect = lambda: state["row"]
        cur.fetchall.side_effect = lambda: list(state["rows"])

        @asynccontextmanager
        async def _cursor_cm(*_args: Any, **_kwargs: Any):
            yield cur

        @asynccontextmanager
        async def _txn_cm():
            yield None

        conn.cursor.side_effect = _cursor_cm
        conn.transaction.side_effect = _txn_cm
        return conn


def _enable_all_channel_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DALTON_ENABLED", "1")
    monkeypatch.setenv("DALTON_PROFILE", "core")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "1")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "1")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_DISCORD", "1")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_WEIXIN", "1")
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-encryption-key-32-bytes-long")
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", _SVC_TOKEN)
    monkeypatch.setenv("CHANNEL_GATEWAY_URL", "http://127.0.0.1:8962")


def _make_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(dalton_router)
    return app


def test_validate_ops_notify_targets_all_five_types_and_dedup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_all_channel_caps(monkeypatch)
    targets = [
        " feishu:chat:oc_example_ops_group ",
        "feishu:user:ou_example_ops_admin",
        "discord:channel:123456789012345678",
        "discord:user:987654321098765432",
        "weixin:user:wx_ops_alice@im.wechat",
        "feishu:chat:oc_example_ops_group",  # duplicate
    ]
    result = mod.validate_ops_notify_targets(targets)
    assert result == [
        "feishu:chat:oc_example_ops_group",
        "feishu:user:ou_example_ops_admin",
        "discord:channel:123456789012345678",
        "discord:user:987654321098765432",
        "weixin:user:wx_ops_alice@im.wechat",
    ]


@pytest.mark.parametrize(
    "bad_target",
    [
        "",
        "   ",
        "feishu:chat:not_oc_prefix",
        "feishu:chat:oc_",
        "feishu:chat:oc_a",
        "feishu:@me",
        "feishu:user:oc_wrong_prefix",
        "discord:channel:1234",
        "discord:channel:notdigits",
        "discord:user:abc12345",
        "weixin:user:has space",
        "weixin:user:extra:colon",
        "slack:channel:123456",
        "feishu:chat:oc_example\nops",
    ],
)
def test_validate_ops_notify_targets_rejects_invalid_formats(
    monkeypatch: pytest.MonkeyPatch,
    bad_target: str,
) -> None:
    _enable_all_channel_caps(monkeypatch)
    with pytest.raises(DeploymentSettingValidationError) as exc_info:
        mod.validate_ops_notify_targets([bad_target])
    assert exc_info.value.errors[0]["reason"] == "invalid_target"


def test_validate_ops_notify_targets_enforces_max_10(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_all_channel_caps(monkeypatch)
    ten = [f"feishu:chat:oc_example_group_{i:02d}" for i in range(10)]
    assert len(mod.validate_ops_notify_targets(ten)) == 10

    eleven = [*ten, "feishu:chat:oc_example_group_10"]
    with pytest.raises(DeploymentSettingValidationError) as exc_info:
        mod.validate_ops_notify_targets(eleven)
    assert any(err["reason"] == "too_many_targets" for err in exc_info.value.errors)


@pytest.mark.parametrize(
    ("disabled_env", "target"),
    [
        ("DALTON_CAP_CHANNEL_FEISHU", "feishu:chat:oc_example_ops_group"),
        ("DALTON_CAP_CHANNEL_FEISHU", "feishu:user:ou_example_ops_admin"),
        ("DALTON_CAP_CHANNEL_DISCORD", "discord:channel:123456789012345678"),
        ("DALTON_CAP_CHANNEL_DISCORD", "discord:user:987654321098765432"),
        ("DALTON_CAP_CHANNEL_WEIXIN", "weixin:user:wx_ops_alice@im.wechat"),
    ],
)
def test_validate_ops_notify_targets_requires_subchannel_capability(
    monkeypatch: pytest.MonkeyPatch,
    disabled_env: str,
    target: str,
) -> None:
    _enable_all_channel_caps(monkeypatch)
    monkeypatch.setenv(disabled_env, "0")
    with pytest.raises(DeploymentSettingValidationError) as exc_info:
        mod.validate_ops_notify_targets([target])
    assert exc_info.value.errors[0]["reason"] == "channel_capability_disabled"


@pytest.mark.asyncio
async def test_write_read_clear_optimistic_lock_audit_and_redis_notify(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_all_channel_caps(monkeypatch)
    store = _FakeDeploymentSettingsStore(revision=0)
    publish_mock = create_autospec(setup_follow.publish_changed)
    monkeypatch.setattr(mod.setup_follow, "publish_changed", publish_mock)

    initial = await mod.read_ops_notify_targets(conn=store.make_conn())
    assert initial.revision == 0
    assert initial.configured is False
    assert initial.targets == ()

    res1 = await mod.write_ops_notify_targets(
        ["feishu:chat:oc_example_ops_group", "discord:channel:123456789012345678"],
        expected_revision=0,
        actor_user_id=_ADMIN_UID,
        client_ip="127.0.0.1",
        conn=store.make_conn(),
    )
    assert res1.revision == 1
    assert res1.changed is True
    assert res1.configured is True
    assert publish_mock.await_count == 1
    assert store.audit[-1]["action"] == "set"
    assert store.audit[-1]["previous_source"] == "unset"
    assert store.audit[-1]["value_fingerprint"].startswith("count=2;")
    assert "oc_example_ops_group" not in store.audit[-1]["value_fingerprint"]

    # Missing expected_revision also raises revision_conflict
    with pytest.raises(DeploymentSettingConflictError) as missing_rev_exc:
        await mod.write_ops_notify_targets(
            ["feishu:chat:oc_example_ops_group"],
            expected_revision=None,
            actor_user_id=_ADMIN_UID,
            conn=store.make_conn(),
        )
    assert missing_rev_exc.value.code == "revision_conflict"
    assert missing_rev_exc.value.current_revision == 1

    # Optimistic lock conflict raises 409 conflict error
    with pytest.raises(DeploymentSettingConflictError) as conflict_exc:
        await mod.write_ops_notify_targets(
            ["feishu:chat:oc_example_ops_group"],
            expected_revision=0,
            actor_user_id=_ADMIN_UID,
            conn=store.make_conn(),
        )
    assert conflict_exc.value.code == "revision_conflict"
    assert conflict_exc.value.current_revision == 1

    # Rotate with matching revision
    res2 = await mod.write_ops_notify_targets(
        ["feishu:chat:oc_example_ops_group"],
        expected_revision=1,
        actor_user_id=_ADMIN_UID,
        conn=store.make_conn(),
    )
    assert res2.revision == 2
    assert store.audit[-1]["action"] == "rotate"
    assert store.audit[-1]["previous_source"] == "saved"

    # Clear persists an explicit empty JSON list so read_ops_notify_targets distinguishes
    # "admin saved [] (silence)" from "never configured (fallback to primary admin DM)".
    res3 = await mod.write_ops_notify_targets(
        [],
        expected_revision=2,
        actor_user_id=_ADMIN_UID,
        conn=store.make_conn(),
    )
    assert res3.revision == 3
    assert res3.changed is True
    assert res3.configured is True
    assert res3.targets == ()
    assert store.deleted_names == []
    assert store.rows[mod.OPS_NOTIFY_TARGETS_SETTING_KEY][0] == "[]"
    assert store.audit[-1]["action"] == "clear"
    assert store.audit[-1]["value_fingerprint"] is None

    after_clear = await mod.read_ops_notify_targets(conn=store.make_conn())
    assert after_clear.revision == 3
    assert after_clear.configured is True
    assert after_clear.targets == ()

    # Saving [] again when already stored as [] is a no-op with configured=True
    res4 = await mod.write_ops_notify_targets(
        [],
        expected_revision=3,
        actor_user_id=_ADMIN_UID,
        conn=store.make_conn(),
    )
    assert res4.revision == 3
    assert res4.changed is False
    assert res4.configured is True
    assert res4.targets == ()


@pytest.mark.asyncio
async def test_list_candidates_uses_bindings_and_admin_dms_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_all_channel_caps(monkeypatch)
    store = _FakeDeploymentSettingsStore(
        chat_bindings=[
            {
                "platform": "feishu",
                "chat_address": "feishu:oc_example_ops_group",
                "chat_name": "运维值班群",
            },
            {
                "platform": "discord",
                "chat_address": "discord:555555555/123456789012345678",
                "chat_name": "#ops-alerts",
            },
        ],
        identities=[
            {
                "user_id": _ADMIN_UID,
                "platform": "feishu",
                "platform_user_id": "ou_example_admin_01",
                "platform_username": "Admin Feishu",
            },
            {
                "user_id": _ADMIN_UID,
                "platform": "discord",
                "platform_user_id": "987654321098765432",
                "platform_username": "Admin Discord",
            },
            {
                "user_id": _MEMBER_UID,
                "platform": "feishu",
                "platform_user_id": "ou_other_member_02",
                "platform_username": "Other Member",
            },
        ],
        weixin_accounts=[
            {
                "user_id": _ADMIN_UID,
                "status": "active",
                "ilink_user_id": "wx_admin_ops@im.wechat",
                "ilink_username": "Admin Weixin",
            }
        ],
    )
    candidates = await mod.list_ops_notify_target_candidates(
        _ADMIN_UID,
        conn=store.make_conn(),
    )
    assert [c["target"] for c in candidates] == [
        "feishu:chat:oc_example_ops_group",
        "discord:channel:123456789012345678",
        "feishu:user:ou_example_admin_01",
        "discord:user:987654321098765432",
        "weixin:user:wx_admin_ops@im.wechat",
    ]

    # Disabling Weixin capability hides Weixin candidate
    monkeypatch.setenv("DALTON_CAP_CHANNEL_WEIXIN", "0")
    candidates_no_wx = await mod.list_ops_notify_target_candidates(
        _ADMIN_UID,
        conn=store.make_conn(),
    )
    assert all(c["platform"] != "weixin" for c in candidates_no_wx)


def _setup_supabase_auth(
    monkeypatch: pytest.MonkeyPatch,
    *,
    caller_uid: str,
) -> None:
    from src.dalton.deployment_credentials import auth as dc_auth
    from tests.unit.dalton.conftest import wire_db_roster_doubles

    monkeypatch.setenv("DALTON_AUTH_MODE", "supabase")
    monkeypatch.setenv("DALTON_PM_USER_IDS", _ADMIN_UID)
    wire_db_roster_doubles(
        monkeypatch,
        roles_by_id={_ADMIN_UID: "admin", _MEMBER_UID: "internal"},
        holder_user_id=_ADMIN_UID,
        patch_members_db=False,
    )

    async def _fake_verify(_credentials: Any, **_kwargs: Any) -> AuthInfo:
        info = create_autospec(AuthInfo, instance=True)
        info.user_id = caller_uid
        return info

    verify_mock = create_autospec(dc_auth.verify_dalton_bearer, side_effect=_fake_verify)
    monkeypatch.setattr(dc_auth, "verify_dalton_bearer", verify_mock)
    admit_mock = create_autospec(dc_auth.admit_caller)
    monkeypatch.setattr(dc_auth, "admit_caller", admit_mock)


def test_admin_endpoints_reject_non_admin_403_and_service_token_403(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_all_channel_caps(monkeypatch)
    _setup_supabase_auth(monkeypatch, caller_uid=_MEMBER_UID)
    client = TestClient(_make_test_app())

    for method, path, payload in [
        ("GET", "/api/v1/dalton/ops-notify-targets", None),
        (
            "PUT",
            "/api/v1/dalton/ops-notify-targets",
            {"expected_revision": 0, "targets": ["feishu:chat:oc_example_ops_group"]},
        ),
        (
            "POST",
            "/api/v1/dalton/ops-notify-targets/test",
            {"target": "feishu:chat:oc_example_ops_group"},
        ),
    ]:
        resp = client.request(
            method,
            path,
            headers={"Authorization": "Bearer member-jwt"},
            json=payload,
        )
        assert resp.status_code == 403

        svc_resp = client.request(
            method,
            path,
            headers={"X-Service-Token": _SVC_TOKEN},
            json=payload,
        )
        assert svc_resp.status_code == 403


def test_admin_endpoints_get_put_conflict_409_and_test_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_all_channel_caps(monkeypatch)
    _setup_supabase_auth(monkeypatch, caller_uid=_ADMIN_UID)

    store = _FakeDeploymentSettingsStore(
        revision=2,
        saved_targets=["feishu:chat:oc_example_ops_group"],
        chat_bindings=[
            {
                "platform": "feishu",
                "chat_address": "feishu:oc_example_ops_group",
                "chat_name": "运维群",
            }
        ],
    )

    @asynccontextmanager
    async def _fake_get_db_conn():
        yield store.make_conn()

    monkeypatch.setattr(mod, "get_db_connection", _fake_get_db_conn)
    publish_mock = create_autospec(setup_follow.publish_changed)
    monkeypatch.setattr(mod.setup_follow, "publish_changed", publish_mock)

    client = TestClient(_make_test_app())
    headers = {"Authorization": "Bearer admin-jwt"}

    get_resp = client.get("/api/v1/dalton/ops-notify-targets", headers=headers)
    assert get_resp.status_code == 200
    body = get_resp.json()
    assert body["revision"] == 2
    assert body["configured"] is True
    assert body["targets"] == ["feishu:chat:oc_example_ops_group"]
    assert body["candidates"][0]["target"] == "feishu:chat:oc_example_ops_group"

    # Missing expected_revision -> 409 revision_conflict
    missing_rev_resp = client.put(
        "/api/v1/dalton/ops-notify-targets",
        headers=headers,
        json={"targets": ["feishu:chat:oc_example_ops_group"]},
    )
    assert missing_rev_resp.status_code == 409
    assert missing_rev_resp.json()["code"] == "revision_conflict"
    assert missing_rev_resp.json()["current_revision"] == 2

    # Missing targets -> 422 (clearing requires explicit targets: [])
    missing_targets_resp = client.put(
        "/api/v1/dalton/ops-notify-targets",
        headers=headers,
        json={"expected_revision": 2},
    )
    assert missing_targets_resp.status_code == 422

    # Optimistic lock conflict -> 409
    conflict_resp = client.put(
        "/api/v1/dalton/ops-notify-targets",
        headers=headers,
        json={
            "expected_revision": 1,
            "targets": ["feishu:chat:oc_example_ops_group"],
        },
    )
    assert conflict_resp.status_code == 409
    assert conflict_resp.json()["code"] == "revision_conflict"
    assert conflict_resp.json()["current_revision"] == 2

    # Valid update -> 200
    put_resp = client.put(
        "/api/v1/dalton/ops-notify-targets",
        headers=headers,
        json={
            "expected_revision": 2,
            "targets": [
                "feishu:chat:oc_example_ops_group",
                "discord:channel:123456789012345678",
            ],
        },
    )
    assert put_resp.status_code == 200
    assert put_resp.json()["revision"] == 3
    assert put_resp.json()["changed"] is True

    # Test send via gateway
    mock_http_resp = create_autospec(httpx.Response, instance=True)
    mock_http_resp.status_code = 200
    mock_http_resp.json.return_value = {
        "ok": True,
        "target": "feishu:chat:oc_example_ops_group",
        "message_id": "om_test_001",
    }
    mock_client = create_autospec(httpx.AsyncClient, instance=True)
    mock_client.__aenter__.return_value = mock_client
    mock_client.__aexit__.return_value = None
    mock_client.post.return_value = mock_http_resp
    client_ctor = create_autospec(httpx.AsyncClient, return_value=mock_client)
    monkeypatch.setattr(mod.httpx, "AsyncClient", client_ctor)

    test_resp = client.post(
        "/api/v1/dalton/ops-notify-targets/test",
        headers=headers,
        json={"target": "feishu:chat:oc_example_ops_group"},
    )
    assert test_resp.status_code == 200
    assert test_resp.json() == {
        "ok": True,
        "target": "feishu:chat:oc_example_ops_group",
        "message_id": "om_test_001",
        "error_code": None,
        "detail": None,
    }
    mock_client.post.assert_awaited_once()
    call_args = mock_client.post.await_args
    assert call_args.args[0] == "http://127.0.0.1:8962/internal/ops-alerts/test"
    assert call_args.kwargs["headers"]["X-Service-Token"] == _SVC_TOKEN
    # The gateway owns the test body; the backend sends only the target.
    assert call_args.kwargs["json"] == {"target": "feishu:chat:oc_example_ops_group"}

    # A target that is not saved is refused before the gateway is called.
    unsaved_resp = client.post(
        "/api/v1/dalton/ops-notify-targets/test",
        headers=headers,
        json={"target": "feishu:chat:oc_example_unsaved_group"},
    )
    assert unsaved_resp.status_code == 422
    assert unsaved_resp.json()["errors"] == [
        {"setting_name": "target", "reason": "target_not_saved"}
    ]
    mock_client.post.assert_awaited_once()


def test_internal_ops_alert_targets_requires_service_token_and_returns_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_all_channel_caps(monkeypatch)
    store = _FakeDeploymentSettingsStore(
        revision=4,
        saved_targets=[
            "feishu:chat:oc_example_ops_group",
            "discord:channel:123456789012345678",
        ],
    )

    @asynccontextmanager
    async def _fake_get_db_conn():
        yield store.make_conn()

    monkeypatch.setattr(mod, "get_db_connection", _fake_get_db_conn)
    client = TestClient(_make_test_app())

    no_tok = client.get("/api/v1/dalton/channels/internal/ops-alert-targets")
    assert no_tok.status_code == 401

    bad_tok = client.get(
        "/api/v1/dalton/channels/internal/ops-alert-targets",
        headers={"X-Service-Token": "wrong-token"},
    )
    assert bad_tok.status_code == 401

    ok_resp = client.get(
        "/api/v1/dalton/channels/internal/ops-alert-targets",
        headers={"X-Service-Token": _SVC_TOKEN},
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json() == {
        "ok": True,
        "revision": 4,
        "configured": True,
        "targets": [
            "feishu:chat:oc_example_ops_group",
            "discord:channel:123456789012345678",
        ],
    }

    # Configured row whose targets are all filtered out by disabled sub-channel -> configured: true, targets: []
    monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "0")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_DISCORD", "0")
    filtered_resp = client.get(
        "/api/v1/dalton/channels/internal/ops-alert-targets",
        headers={"X-Service-Token": _SVC_TOKEN},
    )
    assert filtered_resp.status_code == 200
    assert filtered_resp.json() == {
        "ok": True,
        "revision": 4,
        "configured": True,
        "targets": [],
    }
    monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "1")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_DISCORD", "1")

    # Decrypt error -> 503 (never masquerades as configured: false)
    store.fail_decrypt = True
    decrypt_err_resp = client.get(
        "/api/v1/dalton/channels/internal/ops-alert-targets",
        headers={"X-Service-Token": _SVC_TOKEN},
    )
    assert decrypt_err_resp.status_code == 503
    assert decrypt_err_resp.json()["code"] == "ops_alert_targets_unavailable"
    store.fail_decrypt = False

    # Missing encryption key with existing saved row -> 503
    monkeypatch.delenv("BYOK_ENCRYPTION_KEY", raising=False)
    no_key_resp = client.get(
        "/api/v1/dalton/channels/internal/ops-alert-targets",
        headers={"X-Service-Token": _SVC_TOKEN},
    )
    assert no_key_resp.status_code == 503
    monkeypatch.setenv("BYOK_ENCRYPTION_KEY", "test-encryption-key-32-bytes-long")

    # Unconfigured state when never saved / absent
    store.rows.clear()
    unconf_resp = client.get(
        "/api/v1/dalton/channels/internal/ops-alert-targets",
        headers={"X-Service-Token": _SVC_TOKEN},
    )
    assert unconf_resp.status_code == 200
    assert unconf_resp.json() == {
        "ok": True,
        "revision": 4,
        "configured": False,
        "targets": [],
    }


@pytest.mark.asyncio
async def test_audit_fingerprint_records_all_10_targets_without_truncation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_all_channel_caps(monkeypatch)
    store = _FakeDeploymentSettingsStore(revision=0)
    publish_mock = create_autospec(setup_follow.publish_changed)
    monkeypatch.setattr(mod.setup_follow, "publish_changed", publish_mock)

    ten_targets = [
        "feishu:chat:oc_example_ops_group_01_very_long_identifier",
        "feishu:chat:oc_example_ops_group_02_very_long_identifier",
        "feishu:user:ou_example_ops_admin_03_very_long_identifier",
        "feishu:user:ou_example_ops_admin_04_very_long_identifier",
        "discord:channel:1234567890123456789012",
        "discord:channel:2234567890123456789012",
        "discord:user:3234567890123456789012",
        "discord:user:4234567890123456789012",
        "weixin:user:wx_ops_alpha_very_long_user@im.wechat",
        "weixin:user:wx_ops_beta_very_long_user@im.wechat",
    ]
    await mod.write_ops_notify_targets(
        ten_targets,
        expected_revision=0,
        actor_user_id=_ADMIN_UID,
        conn=store.make_conn(),
    )
    fp = store.audit[-1]["value_fingerprint"]
    assert fp.startswith("count=10;")
    assert len(fp) <= 200
    items = fp.split(";", 1)[1].split(",")
    assert len(items) == 10
    assert all(item.endswith("*") for item in items)
    assert "very_long_identifier" not in fp


def test_ops_notify_routes_return_404_when_channel_gateway_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _enable_all_channel_caps(monkeypatch)
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "0")
    client = TestClient(_make_test_app())

    assert client.get("/api/v1/dalton/ops-notify-targets").status_code == 404
    assert (
        client.put(
            "/api/v1/dalton/ops-notify-targets",
            json={"expected_revision": 0, "targets": []},
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/v1/dalton/ops-notify-targets/test",
            json={"target": "feishu:chat:oc_example_ops_group"},
        ).status_code
        == 404
    )
    assert (
        client.get(
            "/api/v1/dalton/channels/internal/ops-alert-targets",
            headers={"X-Service-Token": _SVC_TOKEN},
        ).status_code
        == 404
    )
