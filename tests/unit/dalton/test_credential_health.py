"""Unit tests for account-level 403 ban / 503 capacity detection, credential marking, and ops alerts."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import logging
from typing import Any
from unittest.mock import create_autospec, patch

import httpx
from psycopg import AsyncConnection, AsyncCursor
import pytest

from src.dalton import credentials as credentials_mod
from src.dalton.capabilities import CapabilityId
from src.dalton.database import muse_tokens as muse_tokens_mod
from src.dalton.llm import credential_health as ch
from src.dalton.llm.providers.antigravity.client import AntigravityApiError
from src.dalton.llm.providers.muse.client import ChatMuseOpenAI
from src.server.services.oauth_health import connection_state


class _StructuredApiError(RuntimeError):
    """Minimal SDK-like exception carrying structured HTTP status and optional body/code."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        body: Any = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body
        if code is not None:
            self.code = code


class _FakeRedis:
    """In-memory async Redis stand-in supporting atomic SET NX EX and DELETE."""

    def __init__(self) -> None:
        self.store: dict[str, tuple[str, int | None]] = {}
        self.set_calls: list[tuple[str, str, bool, int | None]] = []
        self.deleted_keys: list[str] = []

    async def set(
        self,
        key: str,
        value: str,
        *,
        nx: bool = False,
        ex: int | None = None,
    ) -> bool:
        self.set_calls.append((key, value, nx, ex))
        if nx and key in self.store:
            return False
        self.store[key] = (value, ex)
        return True

    async def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            self.deleted_keys.append(key)
            if key in self.store:
                del self.store[key]
                removed += 1
        return removed


class _FakeCache:
    def __init__(self, redis_client: _FakeRedis, *, enabled: bool = True) -> None:
        self.enabled = enabled
        self.client = redis_client


# ---------------------------------------------------------------------------
# 1. Classification tests (production exact wording + same-layer rule)
# ---------------------------------------------------------------------------


def test_classify_three_real_production_samples() -> None:
    ag_tos_403 = AntigravityApiError(
        "Antigravity API error 403: This service has been disabled in this account "
        "for violation of Terms of Service. Please submit an appeal to continue using this product.",
        status=403,
    )
    assert ch.classify_account_ban_403(ag_tos_403) == "tos_violation"

    # Wrapped by an outer non-status exception: inner layer still holds both 403 and TOS phrase
    wrapped_ag_tos = RuntimeError("model call failed")
    wrapped_ag_tos.__cause__ = ag_tos_403
    assert ch.classify_account_ban_403(wrapped_ag_tos) == "tos_violation"

    muse_body = {
        "error": {
            "code": "client_attestation_denied",
            "message": "This API key is billed to a Muse Code subscription. ...",
            "type": "permission_error",
        }
    }
    muse_403 = _StructuredApiError(
        f"Error code: 403 - {muse_body}",
        status_code=403,
        body=muse_body,
    )
    assert ch.classify_account_ban_403(muse_403) == "client_attestation_denied"

    ag_cap_503 = AntigravityApiError(
        "Antigravity API error 503: No capacity available for model gemini-4-neon-high on the server",
        status=503,
    )
    assert ch.is_capacity_exhausted_503(ag_cap_503) is True


def test_classify_account_ban_403_negative_cases() -> None:
    # Regression (codex): "This model is disabled in this account" MUST NOT match
    model_disabled_403 = _StructuredApiError(
        "This model is disabled in this account",
        status_code=403,
        body={"error": {"message": "This model is disabled in this account"}},
    )
    # Removed non-production codes/phrases MUST NOT match
    removed_code_403 = _StructuredApiError(
        "Account disabled",
        status_code=403,
        body={"error": {"code": "account_disabled", "message": "Your account has been disabled."}},
    )
    removed_suspended_403 = _StructuredApiError(
        "Your account has been suspended.",
        status_code=403,
        body={"error": {"code": "account_suspended"}},
    )
    # String-only client_attestation_denied without structured code/body MUST NOT match
    prose_only_muse_code_403 = _StructuredApiError(
        "Error code: 403 - {'error': {'code': 'client_attestation_denied'}}",
        status_code=403,
    )
    # Cross-layer mismatch: outer has 403 without signal, inner has signal with 500
    inner_500_with_code = _StructuredApiError(
        "inner failure",
        status_code=500,
        body={"error": {"code": "client_attestation_denied"}},
    )
    outer_403_cross_layer = _StructuredApiError("outer 403", status_code=403)
    outer_403_cross_layer.__cause__ = inner_500_with_code

    # Plain 403, quota 403, non-403
    plain_model_403 = AntigravityApiError(
        "Antigravity API error 403: Project does not have access to model gemini-4-ultra.",
        status=403,
    )
    quota_403 = _StructuredApiError(
        "You have run out of available resources on your plan.",
        status_code=403,
    )
    status_401 = _StructuredApiError(
        "This service has been disabled in this account for violation of Terms of Service.",
        status_code=401,
        body={"error": {"code": "client_attestation_denied"}},
    )
    prose_only_no_status = RuntimeError(
        "HTTP 403: This service has been disabled in this account for violation of Terms of Service."
    )

    for exc in (
        model_disabled_403,
        removed_code_403,
        removed_suspended_403,
        prose_only_muse_code_403,
        outer_403_cross_layer,
        plain_model_403,
        quota_403,
        status_401,
        prose_only_no_status,
    ):
        assert ch.classify_account_ban_403(exc) is None


def test_is_capacity_exhausted_503_same_layer_and_negative_cases() -> None:
    structured_503 = AntigravityApiError(
        "Antigravity API error 503: upstream busy",
        status=503,
        body=json.dumps(
            {
                "error": {
                    "code": 503,
                    "status": "UNAVAILABLE",
                    "details": [{"reason": "MODEL_CAPACITY_EXHAUSTED"}],
                }
            }
        ),
    )
    assert ch.is_capacity_exhausted_503(structured_503) is True

    # Cross-layer mismatch: outer 503 without signal, inner 429 with capacity text
    inner_429 = AntigravityApiError(
        "Antigravity API error 429: No capacity available for model gemini-4-neon-high",
        status=429,
    )
    outer_503 = _StructuredApiError("upstream 503", status_code=503)
    outer_503.__cause__ = inner_429

    plain_503 = _StructuredApiError("503 Service Unavailable", status_code=503)
    prose_only_503 = RuntimeError(
        "Antigravity API error 503: No capacity available for model gemini-4-neon-high"
    )
    assert ch.is_capacity_exhausted_503(outer_503) is False
    assert ch.is_capacity_exhausted_503(plain_503) is False
    assert ch.is_capacity_exhausted_503(inner_429) is False
    assert ch.is_capacity_exhausted_503(prose_only_503) is False


# ---------------------------------------------------------------------------
# 2. Muse 401 vs 403 SQL + digest guard + async holder lookup (no sync DB)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_muse_401_does_not_write_needs_reauth_at_while_403_does() -> None:
    executed: list[tuple[str, Any]] = []
    cur = create_autospec(AsyncCursor, instance=True)

    async def _execute(
        query: Any,
        params: Any = None,
        *,
        prepare: bool | None = None,
        binary: bool | None = None,
    ) -> Any:
        executed.append((str(query), params))
        return cur

    cur.execute.side_effect = _execute
    cur.rowcount = 1
    conn = create_autospec(AsyncConnection, instance=True)

    @asynccontextmanager
    async def _cursor_cm(*args: Any, **kwargs: Any):
        yield cur

    conn.cursor.side_effect = _cursor_cm

    @asynccontextmanager
    async def _get_db_conn():
        yield conn

    with (
        patch.object(muse_tokens_mod, "get_encryption_key", autospec=True, return_value="enc-key"),
        patch.object(muse_tokens_mod, "get_db_connection", autospec=True, side_effect=_get_db_conn),
    ):
        # Default (401 path): MUST NOT write needs_reauth_at or last_error_code
        ok_401 = await muse_tokens_mod.mark_muse_key_invalid_if_current("holder-1", "key-401")
        assert ok_401 is True
        sql_401, params_401 = executed[0]
        assert "account_id = 'muse-api-key:invalid', updated_at = NOW()" in sql_401
        assert "needs_reauth_at" not in sql_401
        assert "last_error_code" not in sql_401
        assert params_401 == ("holder-1", "enc-key", "key-401")

        # 403 ban path: writes needs_reauth_at = NOW() and last_error_code
        ok_403 = await muse_tokens_mod.mark_muse_key_invalid_if_current(
            "holder-1",
            "key-403",
            mark_needs_reauth=True,
            error_code="client_attestation_denied",
        )
        assert ok_403 is True
        sql_403, params_403 = executed[1]
        assert "account_id = 'muse-api-key:invalid'" in sql_403
        assert "needs_reauth_at = NOW(), last_error_code = %s" in sql_403
        assert params_403 == ("client_attestation_denied", "holder-1", "enc-key", "key-403")

    assert (
        connection_state(
            {
                "account_id": "muse-api-key:invalid",
                "needs_reauth_at": datetime.now(timezone.utc),
                "last_error_code": "client_attestation_denied",
            }
        )
        == "needs_reauth"
    )


@pytest.mark.asyncio
async def test_record_account_ban_digest_match_vs_mismatch_and_no_sync_db() -> None:
    executed: list[tuple[str, Any]] = []
    cur = create_autospec(AsyncCursor, instance=True)
    fake_redis = _FakeRedis()
    fake_cache = _FakeCache(fake_redis)

    async def _execute(
        query: Any,
        params: Any = None,
        *,
        prepare: bool | None = None,
        binary: bool | None = None,
    ) -> Any:
        executed.append((str(query), params))
        return cur

    cur.execute.side_effect = _execute
    conn = create_autospec(AsyncConnection, instance=True)

    @asynccontextmanager
    async def _cursor_cm(*args: Any, **kwargs: Any):
        yield cur

    conn.cursor.side_effect = _cursor_cm

    @asynccontextmanager
    async def _get_db_conn():
        yield conn

    with (
        patch.object(
            credentials_mod,
            "credential_user_id",
            autospec=True,
            side_effect=AssertionError("sync credential_user_id must not be called on 403 path"),
        ),
        patch.object(
            ch,
            "try_resolve_credential_holder_id_async",
            autospec=True,
            return_value=("holder-1", False),
        ) as async_holder_mock,
        patch.object(ch, "get_encryption_key", autospec=True, return_value="enc-key"),
        patch.object(ch, "get_db_connection", autospec=True, side_effect=_get_db_conn),
        patch.object(ch, "get_cache_client", autospec=True, return_value=fake_cache),
        patch.object(ch, "record_provider_event", autospec=True, return_value=1) as event_mock,
    ):
        # Mismatched digest (0 rows updated): does not overwrite, clear cache, or record event
        cur.rowcount = 0
        stale_ok = await ch.record_account_ban(
            user_id="member-1",
            provider="antigravity-oauth",
            error_code="tos_violation",
            token_digest="olddigest1234567",
            model_name="gemini-4-hydrogen-high-oauth",
        )
        assert stale_ok is False
        assert fake_redis.deleted_keys == []
        event_mock.assert_not_called()

        # Matching digest: updates row, clears oauth_active cache asynchronously, logs fixed summary
        cur.rowcount = 1
        current_ok = await ch.record_account_ban(
            user_id="member-1",
            provider="antigravity-oauth",
            error_code="tos_violation",
            token_digest="curdigest7654321",
            model_name="gemini-4-hydrogen-high-oauth",
        )
        assert current_ok is True
        assert async_holder_mock.call_count == 2
        assert "oauth_active:v2:holder-1" in fake_redis.deleted_keys
        assert "oauth_active:holder-1" in fake_redis.deleted_keys
        event_mock.assert_called_once()
        event_detail = event_mock.call_args.kwargs["detail"]
        assert event_detail["summary"] == "上游因违反服务条款停用该账号服务（HTTP 403）"

        sql, params = executed[-1]
        assert "UPDATE user_oauth_tokens" in sql
        assert "needs_reauth_at = NOW()" in sql
        assert "last_error_code = %s" in sql
        assert "pgp_sym_decrypt(access_token, %s)" in sql
        assert params == (
            "tos_violation",
            "holder-1",
            "antigravity-oauth",
            "enc-key",
            "curdigest7654321",
        )


# ---------------------------------------------------------------------------
# 3. Capacity cooldown writes only independent dalton:capacity_unavailable:* key
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_record_capacity_unavailable_writes_only_independent_key() -> None:
    fake_redis = _FakeRedis()
    fake_cache = _FakeCache(fake_redis)

    with (
        patch.object(
            ch,
            "try_resolve_credential_holder_id_async",
            autospec=True,
            return_value=("holder-1", False),
        ),
        patch.object(ch, "get_cache_client", autospec=True, return_value=fake_cache),
    ):
        written_key = await ch.record_capacity_unavailable(
            user_id="member-1",
            provider="antigravity-oauth",
            model_name="gemini-4-neon-high-oauth",
            credential_id="cred-abc",
        )

    assert written_key == (
        "dalton:capacity_unavailable:holder-1:antigravity-oauth:series:gemini-4-neon:cred-abc"
    )
    assert list(fake_redis.store.keys()) == [written_key]
    assert not any(k.startswith("dalton:quota_exhausted") for k in fake_redis.store)

    raw_val, ttl = fake_redis.store[written_key]
    assert ttl == 600
    parsed = json.loads(raw_val)
    assert parsed["reason"] == "capacity_exhausted_503"
    assert parsed["scope_kind"] == "series"
    assert parsed["target"] == "gemini-4-neon"


# ---------------------------------------------------------------------------
# 4. Ops alerts: short lease -> full cooldown, cancellation cleanup, fixed copy
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_model_unavailable_alert_20_concurrent_uses_lease_then_full_cooldown() -> None:
    fake_redis = _FakeRedis()
    fake_cache = _FakeCache(fake_redis)
    http_calls: list[dict[str, Any]] = []
    client_timeouts: list[Any] = []
    real_async_client = httpx.AsyncClient

    def _make_async_client(*, timeout: Any = None, **kwargs: Any) -> Any:
        client_timeouts.append(timeout)
        client = create_autospec(real_async_client, instance=True)

        async def _post(url: str, *, json: Any = None, headers: Any = None, **post_kwargs: Any):
            await asyncio.sleep(0.01)
            http_calls.append({"url": url, "json": json, "headers": headers})
            return httpx.Response(200, json={"ok": True})

        client.post.side_effect = _post
        client.__aenter__.return_value = client
        client.__aexit__.return_value = None
        return client

    with (
        patch.object(
            ch,
            "try_resolve_credential_holder_id_async",
            autospec=True,
            return_value=("holder-1", False),
        ),
        patch.object(ch, "has_capability", autospec=True, return_value=True),
        patch.object(
            ch,
            "get_dalton_channel_gateway_url",
            autospec=True,
            return_value="http://127.0.0.1:8962",
        ),
        patch.object(ch, "get_internal_service_token", autospec=True, return_value="svc-tok"),
        patch.object(ch, "get_cache_client", autospec=True, return_value=fake_cache),
        patch.object(ch.httpx, "AsyncClient", autospec=True, side_effect=_make_async_client),
    ):
        results = await asyncio.gather(
            *(
                ch.send_model_unavailable_alert(
                    kind="account_ban",
                    user_id=f"user-{i}",
                    provider="antigravity-oauth",
                    model_name="gemini-4-hydrogen-high-oauth",
                    reason_code="tos_violation",
                    credential_id="cred-1",
                )
                for i in range(20)
            )
        )

    assert results.count(True) == 1
    assert results.count(False) == 19
    assert len(http_calls) == 1
    assert client_timeouts == [5.0]
    assert http_calls[0]["url"] == "http://127.0.0.1:8962/internal/ops-alerts"
    assert http_calls[0]["json"]["code"] == "model_unavailable"
    assert http_calls[0]["headers"]["X-Service-Token"] == "svc-tok"

    cooldown_key = "dalton:ops_alert:cred_ban:holder-1:antigravity-oauth:cred-1"
    # First claim used short in-flight lease (NX EX 120)
    assert fake_redis.set_calls[0][0] == cooldown_key
    assert fake_redis.set_calls[0][2] is True
    assert fake_redis.set_calls[0][3] == 120
    # After gateway 200 OK, key was extended to full 6h cooldown (21600s)
    assert fake_redis.store[cooldown_key][1] == 21600


@pytest.mark.asyncio
async def test_send_model_unavailable_alert_releases_lease_on_failure() -> None:
    fake_redis = _FakeRedis()
    fake_cache = _FakeCache(fake_redis)
    real_async_client = httpx.AsyncClient
    post_attempts = 0

    def _failing_client(*, timeout: Any = None, **kwargs: Any) -> Any:
        client = create_autospec(real_async_client, instance=True)

        async def _fail_post(*args: Any, **post_kwargs: Any) -> Any:
            nonlocal post_attempts
            post_attempts += 1
            raise httpx.ConnectError("gateway down")

        client.post.side_effect = _fail_post
        client.__aenter__.return_value = client
        client.__aexit__.return_value = None
        return client

    with (
        patch.object(
            ch,
            "try_resolve_credential_holder_id_async",
            autospec=True,
            return_value=("holder-1", False),
        ),
        patch.object(ch, "has_capability", autospec=True, return_value=True),
        patch.object(
            ch,
            "get_dalton_channel_gateway_url",
            autospec=True,
            return_value="http://127.0.0.1:8962",
        ),
        patch.object(ch, "get_internal_service_token", autospec=True, return_value="svc-tok"),
        patch.object(ch, "get_cache_client", autospec=True, return_value=fake_cache),
        patch.object(ch.httpx, "AsyncClient", autospec=True, side_effect=_failing_client),
    ):
        ok = await ch.send_model_unavailable_alert(
            kind="capacity_unavailable",
            user_id="member-1",
            provider="antigravity-oauth",
            model_name="gemini-4-neon-high-oauth",
            reason_code="capacity_exhausted_503",
            credential_id="cred-1",
        )

    assert ok is False
    assert post_attempts == 1
    expected_key = "dalton:ops_alert:cred_cap503:holder-1:antigravity-oauth:gemini-4-neon:cred-1"
    assert expected_key not in fake_redis.store
    assert expected_key in fake_redis.deleted_keys
    assert fake_redis.set_calls[0][3] == 120


@pytest.mark.asyncio
async def test_send_model_unavailable_alert_deletes_lease_when_cancelled() -> None:
    fake_redis = _FakeRedis()
    fake_cache = _FakeCache(fake_redis)
    real_async_client = httpx.AsyncClient
    post_started = asyncio.Event()
    never_finish = asyncio.Event()

    def _hanging_client(*, timeout: Any = None, **kwargs: Any) -> Any:
        client = create_autospec(real_async_client, instance=True)

        async def _slow_post(*args: Any, **post_kwargs: Any) -> Any:
            post_started.set()
            await never_finish.wait()
            return httpx.Response(200, json={"ok": True})

        client.post.side_effect = _slow_post
        client.__aenter__.return_value = client
        client.__aexit__.return_value = None
        return client

    with (
        patch.object(ch, "has_capability", autospec=True, return_value=True),
        patch.object(
            ch,
            "get_dalton_channel_gateway_url",
            autospec=True,
            return_value="http://127.0.0.1:8962",
        ),
        patch.object(ch, "get_internal_service_token", autospec=True, return_value="svc-tok"),
        patch.object(ch, "get_cache_client", autospec=True, return_value=fake_cache),
        patch.object(ch.httpx, "AsyncClient", autospec=True, side_effect=_hanging_client),
    ):
        task = asyncio.create_task(
            ch.send_model_unavailable_alert(
                kind="account_ban",
                user_id="member-1",
                cred_user_id="holder-1",
                provider="muse-oauth",
                model_name="muse-spark-1.3-oauth",
                reason_code="client_attestation_denied",
                credential_id="cred-cancel",
            )
        )
        await post_started.wait()
        cooldown_key = "dalton:ops_alert:cred_ban:holder-1:muse-oauth:cred-cancel"
        assert cooldown_key in fake_redis.store
        assert fake_redis.store[cooldown_key][1] == 120

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert cooldown_key not in fake_redis.store
    assert cooldown_key in fake_redis.deleted_keys


@pytest.mark.asyncio
async def test_send_model_unavailable_alert_no_http_without_gateway_capability(
    caplog: pytest.LogCaptureFixture,
) -> None:
    http_client_ctor = create_autospec(httpx.AsyncClient)

    def _cap_disabled(cap: CapabilityId | str, **kwargs: Any) -> bool:
        assert cap == CapabilityId.CHANNEL_GATEWAY
        return False

    with (
        caplog.at_level(logging.WARNING, logger=ch.__name__),
        patch.object(ch, "has_capability", autospec=True, side_effect=_cap_disabled),
        patch.object(ch.httpx, "AsyncClient", http_client_ctor),
    ):
        ok = await ch.send_model_unavailable_alert(
            kind="account_ban",
            user_id="solo-user",
            provider="antigravity-oauth",
            model_name="gemini-4-hydrogen-high-oauth",
            reason_code="tos_violation",
        )

    assert ok is False
    http_client_ctor.assert_not_called()
    assert any("CHANNEL_GATEWAY" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_alert_body_uses_fixed_copy_without_upstream_raw_text_or_credentials() -> None:
    fake_redis = _FakeRedis()
    fake_cache = _FakeCache(fake_redis)
    captured_payloads: list[dict[str, Any]] = []
    real_async_client = httpx.AsyncClient

    def _make_async_client(*, timeout: Any = None, **kwargs: Any) -> Any:
        client = create_autospec(real_async_client, instance=True)

        async def _post(url: str, *, json: Any = None, headers: Any = None, **post_kwargs: Any):
            captured_payloads.append(json)
            return httpx.Response(200, json={"ok": True})

        client.post.side_effect = _post
        client.__aenter__.return_value = client
        client.__aexit__.return_value = None
        return client

    upstream_raw_snippet = "This API key is billed to a Muse Code subscription. owner@everflow.ai"
    muse_403 = _StructuredApiError(
        f"Error code: 403 - {upstream_raw_snippet}",
        status_code=403,
        body={
            "error": {
                "code": "client_attestation_denied",
                "message": upstream_raw_snippet,
                "type": "permission_error",
            }
        },
    )
    secret_key = "muse_secret_key_abcdef123456"
    client = ChatMuseOpenAI(
        model="muse-spark-1.3",
        api_key=secret_key,
        muse_user_id="user-muse-1",
        muse_cred_user_id="holder-muse",
    )

    with (
        patch.object(
            ChatMuseOpenAI.__mro__[1],
            "_agenerate",
            autospec=True,
            side_effect=muse_403,
        ),
        patch.object(
            credentials_mod,
            "credential_user_id",
            autospec=True,
            side_effect=AssertionError("sync credential_user_id must not be called on 403 path"),
        ),
        patch.object(
            muse_tokens_mod,
            "mark_muse_key_invalid_if_current",
            autospec=True,
            return_value=True,
        ),
        patch.object(ch, "record_provider_event", autospec=True, return_value=1),
        patch.object(ch, "has_capability", autospec=True, return_value=True),
        patch.object(
            ch,
            "get_dalton_channel_gateway_url",
            autospec=True,
            return_value="http://127.0.0.1:8962",
        ),
        patch.object(ch, "get_internal_service_token", autospec=True, return_value="svc-tok"),
        patch.object(ch, "get_cache_client", autospec=True, return_value=fake_cache),
        patch.object(ch.httpx, "AsyncClient", autospec=True, side_effect=_make_async_client),
    ):
        with pytest.raises(_StructuredApiError) as exc_info:
            await client._agenerate([])
        await _drain_health_tasks()

    assert exc_info.value is muse_403
    assert len(captured_payloads) == 1
    detail = captured_payloads[0]["detail"]
    assert upstream_raw_snippet not in detail
    assert "billed to a Muse Code subscription" not in detail
    assert "owner@everflow.ai" not in detail
    assert secret_key not in detail
    assert "Muse Code（muse-oauth）" in detail
    assert "muse-spark-1.3" in detail
    assert "client_attestation_denied" in detail
    assert "上游拒绝当前客户端凭据校验（HTTP 403）" in detail
    assert "处置：" in detail


# ---------------------------------------------------------------------------
# 5. Muse client integration: 0 rows updated / DB failure skips alert
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_muse_client_403_zero_rows_updated_skips_alert_and_logs_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_key = "muse_stale_key_for_403_test"
    client = ChatMuseOpenAI(
        model="muse-spark-1.3",
        api_key=secret_key,
        muse_user_id="user-muse-1",
        muse_cred_user_id="holder-muse",
    )
    muse_403 = _StructuredApiError(
        "Error code: 403",
        status_code=403,
        body={
            "error": {
                "code": "client_attestation_denied",
                "message": "This API key is billed to a Muse Code subscription.",
                "type": "permission_error",
            }
        },
    )

    with (
        caplog.at_level(logging.WARNING),
        patch.object(
            ChatMuseOpenAI.__mro__[1],
            "_agenerate",
            autospec=True,
            side_effect=muse_403,
        ),
        patch.object(ch, "record_account_ban", autospec=True, return_value=False) as ban_mock,
        patch.object(ch, "send_model_unavailable_alert", autospec=True) as alert_mock,
    ):
        with pytest.raises(_StructuredApiError) as exc_info:
            await client._agenerate([])
        await _drain_health_tasks()

    assert exc_info.value is muse_403
    ban_mock.assert_called_once()
    alert_mock.assert_not_called()
    assert any("did not update credential row" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_muse_client_ordinary_403_does_not_mark_or_alert() -> None:
    client = ChatMuseOpenAI(
        model="muse-spark-1.3",
        api_key="muse_key_ordinary_403",
        muse_user_id="user-muse-2",
        muse_cred_user_id="holder-muse",
    )
    plain_403 = _StructuredApiError(
        "This model is disabled in this account",
        status_code=403,
        body={"error": {"code": "permission_denied", "message": "This model is disabled in this account"}},
    )

    with (
        patch.object(
            ChatMuseOpenAI.__mro__[1],
            "_agenerate",
            autospec=True,
            side_effect=plain_403,
        ),
        patch.object(ch, "record_account_ban", autospec=True) as ban_mock,
        patch.object(ch, "send_model_unavailable_alert", autospec=True) as alert_mock,
    ):
        with pytest.raises(_StructuredApiError) as exc_info:
            await client._agenerate([])

    assert exc_info.value is plain_403
    ban_mock.assert_not_called()
    alert_mock.assert_not_called()


# ---------------------------------------------------------------------------
# 6. ModelResilienceMiddleware integration (403 ban / 503 exhaustion / sync / E2E)
# ---------------------------------------------------------------------------


def _make_antigravity_oauth_double(
    model_name: str = "gemini-4-hydrogen-high-oauth",
    *,
    user_id: str = "member-1",
    access_token: str = "ag-access-token-live",
    account_id: str = "acct-ag-1",
    email: str = "team@everflow.test",
    updated_at: datetime | None = None,
) -> Any:
    from src.dalton.llm.oauth_refresh import (
        OAuthRebuildSpec,
        credential_identity,
        tag_oauth_client,
        token_digest,
    )
    from src.dalton.llm.providers.antigravity.client import ChatAntigravity

    client = create_autospec(ChatAntigravity, instance=True)
    client.model = model_name
    client.metadata = {
        "manifest_model": model_name,
        "billing_type": "oauth",
        "pricing_provider": "antigravity-oauth",
    }
    client.profile = None
    return tag_oauth_client(
        client,
        OAuthRebuildSpec(
            user_id=user_id,
            model_name=model_name,
            provider="antigravity-oauth",
            token_digest=token_digest(access_token),
            account_id=account_id,
            credential_id=credential_identity(
                account_id=account_id,
                email=email,
                updated_at=updated_at or datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc),
            ),
        ),
    )


def _make_model_request(client: Any) -> Any:
    from langchain.agents.middleware.types import ModelRequest
    from langchain_core.messages import HumanMessage

    return ModelRequest(
        model=client,
        messages=[HumanMessage("hello")],
        state={"messages": []},
    )


async def _drain_health_tasks() -> None:
    if ch._BACKGROUND_HEALTH_TASKS:
        await asyncio.gather(*list(ch._BACKGROUND_HEALTH_TASKS), return_exceptions=True)


@pytest.mark.asyncio
async def test_resilience_middleware_403_ban_and_503_exhausted_record_and_alert_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from langchain.agents.middleware.types import ModelResponse
    from ptc_agent.agent.middleware.model_resilience import ModelResilienceMiddleware
    from src.dalton.llm.oauth_refresh import token_digest

    # 1) Account-ban 403 triggers record_account_ban + send_model_unavailable_alert once
    ag_client_403 = _make_antigravity_oauth_double(
        model_name="gemini-4-hydrogen-high-oauth",
        user_id="member-1",
        access_token="ag-banned-token",
    )
    ban_exc = AntigravityApiError(
        "Antigravity API error 403: This service has been disabled in this account "
        "for violation of Terms of Service. Please submit an appeal.",
        status=403,
    )
    mw_403 = ModelResilienceMiddleware(
        primary_name="gemini-4-hydrogen-high-oauth",
        primary_client=ag_client_403,
        max_retries=3,
        jitter=False,
    )
    attempts_403 = 0

    async def _fail_403(_req: Any) -> ModelResponse:
        nonlocal attempts_403
        attempts_403 += 1
        raise ban_exc

    with (
        patch.object(ch, "record_account_ban", autospec=True, return_value=True) as ban_mock,
        patch.object(ch, "send_model_unavailable_alert", autospec=True, return_value=True) as alert_mock,
    ):
        with pytest.raises(AntigravityApiError) as exc_info:
            await mw_403.awrap_model_call(_make_model_request(ag_client_403), _fail_403)
        await _drain_health_tasks()

    assert exc_info.value is ban_exc
    assert attempts_403 == 1
    ban_mock.assert_awaited_once()
    assert ban_mock.call_args.kwargs["user_id"] == "member-1"
    assert ban_mock.call_args.kwargs["provider"] == "antigravity-oauth"
    assert ban_mock.call_args.kwargs["error_code"] == "tos_violation"
    assert ban_mock.call_args.kwargs["token_digest"] == token_digest("ag-banned-token")
    assert ban_mock.call_args.kwargs["model_name"] == "gemini-4-hydrogen-high-oauth"
    alert_mock.assert_awaited_once()
    assert alert_mock.call_args.kwargs["kind"] == "account_ban"
    assert alert_mock.call_args.kwargs["reason_code"] == "tos_violation"

    # 2) Antigravity capacity 503 retries exhausted -> record_capacity_unavailable + alert once
    sleeps: list[float] = []

    async def _fake_sleep(delay: float, *args: Any, **kwargs: Any) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", create_autospec(asyncio.sleep, side_effect=_fake_sleep))

    ag_client_503 = _make_antigravity_oauth_double(
        model_name="gemini-4-neon-high-oauth",
        user_id="member-1",
        access_token="ag-cap-token",
    )
    mw_503 = ModelResilienceMiddleware(
        primary_name="gemini-4-neon-high-oauth",
        primary_client=ag_client_503,
        max_retries=3,
        jitter=False,
    )
    attempts_503 = 0
    last_503: AntigravityApiError | None = None

    async def _fail_503(_req: Any) -> ModelResponse:
        nonlocal attempts_503, last_503
        attempts_503 += 1
        last_503 = AntigravityApiError(
            "Antigravity API error 503: No capacity available for model gemini-4-neon-high on the server",
            status=503,
        )
        raise last_503

    with (
        patch.object(
            ch,
            "record_capacity_unavailable",
            autospec=True,
            return_value="dalton:capacity_unavailable:holder:antigravity-oauth:series:gemini-4-neon",
        ) as cap_mock,
        patch.object(ch, "send_model_unavailable_alert", autospec=True, return_value=True) as alert_503_mock,
    ):
        with pytest.raises(AntigravityApiError) as exc_info_503:
            await mw_503.awrap_model_call(_make_model_request(ag_client_503), _fail_503)
        await _drain_health_tasks()

    assert exc_info_503.value is last_503
    assert attempts_503 == 4
    assert sleeps == [5.0, 15.0, 30.0]
    cap_mock.assert_awaited_once()
    assert cap_mock.call_args.kwargs["user_id"] == "member-1"
    assert cap_mock.call_args.kwargs["provider"] == "antigravity-oauth"
    assert cap_mock.call_args.kwargs["model_name"] == "gemini-4-neon-high-oauth"
    alert_503_mock.assert_awaited_once()
    assert alert_503_mock.call_args.kwargs["kind"] == "capacity_unavailable"
    assert alert_503_mock.call_args.kwargs["reason_code"] == "capacity_exhausted_503"


@pytest.mark.asyncio
async def test_resilience_middleware_ordinary_403_and_single_503_do_not_trigger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from langchain.agents.middleware.types import ModelResponse
    from langchain_core.messages import AIMessage
    from ptc_agent.agent.middleware.model_resilience import ModelResilienceMiddleware
    from src.dalton.llm.providers.antigravity.client import ChatAntigravity

    async def _fake_sleep(delay: float, *args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", create_autospec(asyncio.sleep, side_effect=_fake_sleep))

    ag_client = _make_antigravity_oauth_double()

    with (
        patch.object(ch, "record_account_ban", autospec=True) as ban_mock,
        patch.object(ch, "record_capacity_unavailable", autospec=True) as cap_mock,
        patch.object(ch, "send_model_unavailable_alert", autospec=True) as alert_mock,
    ):
        # 1) Ordinary 403 (single model permission denied)
        plain_403 = AntigravityApiError(
            "Antigravity API error 403: Project does not have access to model gemini-4-ultra.",
            status=403,
        )
        mw_plain = ModelResilienceMiddleware(
            primary_name="gemini-4-hydrogen-high-oauth",
            primary_client=ag_client,
            max_retries=3,
            jitter=False,
        )

        async def _raise_plain_403(_req: Any) -> ModelResponse:
            raise plain_403

        with pytest.raises(AntigravityApiError):
            await mw_plain.awrap_model_call(_make_model_request(ag_client), _raise_plain_403)

        # 2) Non-subscription (BYOK) client hitting TOS 403
        byok_client = create_autospec(ChatAntigravity, instance=True)
        byok_client.model = "gemini-4-pro"
        byok_client.metadata = {"manifest_model": "gemini-4-pro", "billing_type": "byok"}
        byok_client.profile = None
        mw_byok = ModelResilienceMiddleware(
            primary_name="gemini-4-pro",
            primary_client=byok_client,
            max_retries=3,
            jitter=False,
        )

        async def _raise_byok_403(_req: Any) -> ModelResponse:
            raise AntigravityApiError(
                "Antigravity API error 403: This service has been disabled in this account "
                "for violation of Terms of Service.",
                status=403,
            )

        with pytest.raises(AntigravityApiError):
            await mw_byok.awrap_model_call(_make_model_request(byok_client), _raise_byok_403)

        # 3) Single 503 that recovers on retry
        mw_single_503 = ModelResilienceMiddleware(
            primary_name="gemini-4-hydrogen-high-oauth",
            primary_client=ag_client,
            max_retries=3,
            jitter=False,
        )
        single_calls = 0
        ok_resp = ModelResponse(result=[AIMessage("ok")])

        async def _one_503_then_ok(_req: Any) -> ModelResponse:
            nonlocal single_calls
            single_calls += 1
            if single_calls == 1:
                raise AntigravityApiError(
                    "Antigravity API error 503: No capacity available for model gemini-4-hydrogen-high on the server",
                    status=503,
                )
            return ok_resp

        res = await mw_single_503.awrap_model_call(_make_model_request(ag_client), _one_503_then_ok)
        assert res is ok_resp
        assert single_calls == 2

        # 4) Single mid-stream 503 (output already emitted, 0 retries)
        mw_mid = ModelResilienceMiddleware(
            primary_name="gemini-4-hydrogen-high-oauth",
            primary_client=ag_client,
            max_retries=3,
            jitter=False,
        )

        async def _mid_stream_503(_req: Any) -> ModelResponse:
            raise AntigravityApiError(
                "Antigravity API error 503: No capacity available for model gemini-4-hydrogen-high on the server",
                status=503,
                mid_stream=True,
            )

        with pytest.raises(AntigravityApiError):
            await mw_mid.awrap_model_call(_make_model_request(ag_client), _mid_stream_503)

        # 5) Single 503 with max_retries=0 (no retry exhaustion)
        mw_zero_retry = ModelResilienceMiddleware(
            primary_name="gemini-4-hydrogen-high-oauth",
            primary_client=ag_client,
            max_retries=0,
            jitter=False,
        )

        async def _single_no_retry_503(_req: Any) -> ModelResponse:
            raise AntigravityApiError(
                "Antigravity API error 503: No capacity available for model gemini-4-hydrogen-high on the server",
                status=503,
            )

        with pytest.raises(AntigravityApiError):
            await mw_zero_retry.awrap_model_call(_make_model_request(ag_client), _single_no_retry_503)

    ban_mock.assert_not_called()
    cap_mock.assert_not_called()
    alert_mock.assert_not_called()


@pytest.mark.asyncio
async def test_resilience_middleware_recording_failure_does_not_affect_original_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from langchain.agents.middleware.types import ModelResponse
    from ptc_agent.agent.middleware.model_resilience import ModelResilienceMiddleware

    async def _fake_sleep(delay: float, *args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", create_autospec(asyncio.sleep, side_effect=_fake_sleep))

    ag_client = _make_antigravity_oauth_double()
    ban_exc = AntigravityApiError(
        "Antigravity API error 403: This service has been disabled in this account "
        "for violation of Terms of Service.",
        status=403,
    )
    mw_403 = ModelResilienceMiddleware(
        primary_name="gemini-4-hydrogen-high-oauth",
        primary_client=ag_client,
        max_retries=3,
        jitter=False,
    )

    async def _raise_403(_req: Any) -> ModelResponse:
        raise ban_exc

    with patch.object(
        ch, "record_account_ban", autospec=True, side_effect=RuntimeError("db crashed")
    ):
        with pytest.raises(AntigravityApiError) as exc_info_403:
            await mw_403.awrap_model_call(_make_model_request(ag_client), _raise_403)
        await _drain_health_tasks()
    assert exc_info_403.value is ban_exc

    cap_exc = AntigravityApiError(
        "Antigravity API error 503: No capacity available for model gemini-4-hydrogen-high on the server",
        status=503,
    )
    mw_503 = ModelResilienceMiddleware(
        primary_name="gemini-4-hydrogen-high-oauth",
        primary_client=ag_client,
        max_retries=2,
        jitter=False,
    )

    async def _raise_503(_req: Any) -> ModelResponse:
        raise cap_exc

    with patch.object(
        ch,
        "record_capacity_unavailable",
        autospec=True,
        side_effect=RuntimeError("redis crashed"),
    ):
        with pytest.raises(AntigravityApiError) as exc_info_503:
            await mw_503.awrap_model_call(_make_model_request(ag_client), _raise_503)
        await _drain_health_tasks()
    assert exc_info_503.value is cap_exc


@pytest.mark.asyncio
async def test_resilience_middleware_sync_path_schedules_background_task_without_asyncio_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from langchain.agents.middleware.types import ModelResponse
    from ptc_agent.agent.middleware.model_resilience import ModelResilienceMiddleware

    ag_client = _make_antigravity_oauth_double()
    ban_exc = AntigravityApiError(
        "Antigravity API error 403: This service has been disabled in this account "
        "for violation of Terms of Service.",
        status=403,
    )
    mw = ModelResilienceMiddleware(
        primary_name="gemini-4-hydrogen-high-oauth",
        primary_client=ag_client,
        max_retries=3,
        jitter=False,
    )

    def _sync_fail(_req: Any) -> ModelResponse:
        raise ban_exc

    run_spy = create_autospec(
        asyncio.run,
        side_effect=AssertionError("sync path must never call asyncio.run"),
    )
    monkeypatch.setattr(asyncio, "run", run_spy)

    with (
        patch.object(ModelResilienceMiddleware, "_quota_skipped", autospec=True, return_value=False),
        patch.object(ch, "record_account_ban", autospec=True, return_value=True) as ban_mock,
        patch.object(ch, "send_model_unavailable_alert", autospec=True, return_value=True) as alert_mock,
    ):
        with pytest.raises(AntigravityApiError) as exc_info:
            mw.wrap_model_call(_make_model_request(ag_client), _sync_fail)
        if ch._BACKGROUND_HEALTH_TASKS:
            await asyncio.gather(*list(ch._BACKGROUND_HEALTH_TASKS))

    assert exc_info.value is ban_exc
    run_spy.assert_not_called()
    ban_mock.assert_awaited_once()
    alert_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_antigravity_403_marks_shared_holder_row_and_next_automation_switches_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end: Antigravity 403 -> record_account_ban (holder row) -> get_oauth_connection
    -> inspect_subscription_availability -> resolve_automation_turn_llm_config switches model."""
    from datetime import timedelta
    from types import SimpleNamespace

    from langchain.agents.middleware.types import ModelResponse
    from ptc_agent.agent.middleware.model_resilience import ModelResilienceMiddleware
    from src.dalton import settings as dalton_settings_mod
    from src.dalton.llm import unattended_fallback as uf
    from src.dalton.llm.oauth_refresh import token_digest
    from src.dalton.services import automation_subscription_fallback as auto_fb_mod
    from src.dalton.services.team_model_catalog.snapshot import RouteFingerprint
    from src.server.database import oauth_tokens as oauth_tokens_db
    from src.server.services.llm import user_models
    from src.server.services.policy import ALLOW_ALL

    holder_id = "admin-holder"
    ag_token = "ag-shared-secret-token"
    saved_at = datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc)

    # Simulated user_oauth_tokens table shared by record_account_ban and get_oauth_connection
    oauth_table: dict[tuple[str, str], dict[str, Any]] = {
        (holder_id, "antigravity-oauth"): {
            "user_id": holder_id,
            "provider": "antigravity-oauth",
            "access_token_digest": token_digest(ag_token),
            "account_id": "acct-ag-team",
            "email": "team@everflow.test",
            "plan_type": "ultra",
            "expires_at": datetime.now(timezone.utc) + timedelta(hours=2),
            "updated_at": saved_at,
            "needs_reauth_at": None,
            "last_error_code": None,
        },
        (holder_id, "codex-oauth"): {
            "user_id": holder_id,
            "provider": "codex-oauth",
            "access_token_digest": token_digest("cx-shared-token"),
            "account_id": "acct-cx-team",
            "email": "team@everflow.test",
            "plan_type": "pro",
            "expires_at": datetime.now(timezone.utc) + timedelta(hours=2),
            "updated_at": saved_at,
            "needs_reauth_at": None,
            "last_error_code": None,
        },
    }

    @asynccontextmanager
    async def _shared_db_conn():
        conn = create_autospec(AsyncConnection, instance=True)

        @asynccontextmanager
        async def _cursor(*args: Any, **kwargs: Any):
            cur = create_autospec(AsyncCursor, instance=True)
            fetched: dict[str, Any] | None = None

            async def _execute(
                query: Any,
                params: Any = None,
                *,
                prepare: bool | None = None,
                binary: bool | None = None,
            ) -> Any:
                nonlocal fetched
                sql = str(query)
                if "UPDATE user_oauth_tokens" in sql:
                    code, uid, prov, _enc, dig = params
                    row = oauth_table.get((uid, prov))
                    if row is not None and row["access_token_digest"] == dig:
                        row["needs_reauth_at"] = datetime.now(timezone.utc)
                        row["last_error_code"] = code
                        cur.rowcount = 1
                    else:
                        cur.rowcount = 0
                elif "FROM user_oauth_tokens" in sql:
                    uid, prov = params
                    row = oauth_table.get((uid, prov))
                    if row is None:
                        fetched = None
                    else:
                        # Mirror oauth_tokens._LIVE_FLAG: needs_reauth_at >= updated_at
                        live_flag = (
                            row["needs_reauth_at"] is not None
                            and row["needs_reauth_at"] >= row["updated_at"]
                        )
                        fetched = {
                            "account_id": row["account_id"],
                            "email": row["email"],
                            "plan_type": row["plan_type"],
                            "expires_at": row["expires_at"],
                            "updated_at": row["updated_at"],
                            "needs_reauth_at": row["needs_reauth_at"] if live_flag else None,
                            "last_error_code": row["last_error_code"] if live_flag else None,
                        }
                return cur

            async def _fetchone() -> Any:
                return fetched

            cur.execute.side_effect = _execute
            cur.fetchone.side_effect = _fetchone
            cur.rowcount = 0
            yield cur

        conn.cursor.side_effect = _cursor
        yield conn

    fake_redis = _FakeRedis()
    fake_cache = _FakeCache(fake_redis)

    # Step 1: Member 1 hits Antigravity 403 TOS ban through ModelResilienceMiddleware
    ag_client = _make_antigravity_oauth_double(
        model_name="gemini-4-hydrogen-high-oauth",
        user_id="member-1",
        access_token=ag_token,
        account_id="acct-ag-team",
        email="team@everflow.test",
        updated_at=saved_at,
    )
    ban_exc = AntigravityApiError(
        "Antigravity API error 403: This service has been disabled in this account "
        "for violation of Terms of Service.",
        status=403,
    )
    mw = ModelResilienceMiddleware(
        primary_name="gemini-4-hydrogen-high-oauth",
        primary_client=ag_client,
        max_retries=3,
        jitter=False,
    )

    async def _fail_403(_req: Any) -> ModelResponse:
        raise ban_exc

    monkeypatch.setenv("DALTON_UNATTENDED_QUOTA_FALLBACK_ENABLED", "1")
    monkeypatch.delenv("DALTON_UNATTENDED_CASH_FALLBACK_ENABLED", raising=False)

    sub_map = {
        "gemini-4-hydrogen-high-oauth": ("antigravity-oauth", "antigravity-oauth", "gemini-4-hydrogen-high", False),
        "gemini-4-neon-medium-oauth": ("antigravity-oauth", "antigravity-oauth", "gemini-4-neon-medium", False),
        "gpt-6.2-sol-oauth": ("codex-oauth", "codex-oauth", "gpt-6.2-sol", False),
    }

    async def _fake_resolve_llm_config(base_cfg: Any, uid: str, model_name: str | None, *args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(llm=SimpleNamespace(name=model_name), llm_client=object())

    async def _fake_resolve_route(mk: str, **kwargs: Any) -> RouteFingerprint:
        prov = sub_map[mk][0]
        return RouteFingerprint(
            model_key=mk,
            provider=prov,
            model_id=sub_map[mk][2],
            bound_base_url=None,
            key_fingerprint=None,
            billing="oauth",
        )

    from src.server.services import account as account_svc
    from src.utils.cache import redis_cache as redis_cache_mod

    with (
        patch.object(
            ch,
            "try_resolve_credential_holder_id_async",
            autospec=True,
            return_value=(holder_id, False),
        ),
        patch.object(
            oauth_tokens_db,
            "credential_user_id",
            autospec=True,
            return_value=holder_id,
        ),
        patch.object(ch, "get_encryption_key", autospec=True, return_value="enc-key"),
        patch.object(ch, "get_db_connection", autospec=True, side_effect=_shared_db_conn),
        patch.object(oauth_tokens_db, "get_db_connection", autospec=True, side_effect=_shared_db_conn),
        patch.object(ch, "get_cache_client", autospec=True, return_value=fake_cache),
        patch.object(redis_cache_mod, "get_cache_client", autospec=True, return_value=fake_cache),
        patch.object(ch, "record_provider_event", autospec=True, return_value=1),
        patch.object(ch, "send_model_unavailable_alert", autospec=True, return_value=True) as alert_mock,
        patch.object(
            uf,
            "_resolve_model_subscription_info",
            autospec=True,
            side_effect=lambda m, **_kw: sub_map.get(m, (None, "", m, False)),
        ),
        patch.object(
            uf,
            "is_verified_system_subscription_model",
            autospec=True,
            side_effect=lambda m: m in sub_map,
        ),
        patch.object(
            uf,
            "_classify_candidate_billing",
            autospec=True,
            side_effect=lambda m, **_kw: ("oauth", sub_map[m][0]),
        ),
        patch.object(
            dalton_settings_mod,
            "get_dalton_config",
            autospec=True,
            return_value=dalton_settings_mod.DaltonConfig(
                internal_llm=dalton_settings_mod.DaltonInternalLLMConfig(
                    allowed_models=[
                        "gemini-4-hydrogen-high-oauth",
                        "gemini-4-neon-medium-oauth",
                        "gpt-6.2-sol-oauth",
                    ]
                )
            ),
        ),
        patch.object(account_svc, "require_policy", autospec=True, return_value=ALLOW_ALL),
        patch.object(uf, "resolve_live_route_fingerprint", autospec=True, side_effect=_fake_resolve_route),
        patch.object(user_models, "get_model_preference", autospec=True, return_value={}),
        patch.object(auto_fb_mod, "resolve_llm_config", autospec=True, side_effect=_fake_resolve_llm_config),
    ):
        with pytest.raises(AntigravityApiError) as exc_info:
            await mw.awrap_model_call(_make_model_request(ag_client), _fail_403)
        assert exc_info.value is ban_exc
        await _drain_health_tasks()
        alert_mock.assert_awaited_once()

        # Verify record_account_ban wrote needs_reauth_at onto the shared holder's row
        assert oauth_table[(holder_id, "antigravity-oauth")]["needs_reauth_at"] is not None
        assert oauth_table[(holder_id, "antigravity-oauth")]["last_error_code"] == "tos_violation"

        # Step 2: Member 2's next scheduled task probes the SAME holder row via real get_oauth_connection
        avail = await uf.inspect_subscription_availability(
            "member-2", "gemini-4-hydrogen-high-oauth"
        )
        assert avail.available is False
        assert avail.kind == "auth_unavailable"
        assert avail.refusal_code == "tos_violation"

        # Step 3: Member 2's automation pre-dispatch skips banned Antigravity (hydrogen & neon)
        # and switches to Codex subscription candidate gpt-6.2-sol-oauth
        cfg, record = await auto_fb_mod.resolve_automation_turn_llm_config(
            SimpleNamespace(),
            "member-2",
            "gemini-4-hydrogen-high-oauth",
        )
        assert cfg.llm.name == "gpt-6.2-sol-oauth"
        assert record is not None
        assert record["original_model"] == "gemini-4-hydrogen-high-oauth"
        assert record["fallback_model"] == "gpt-6.2-sol-oauth"
        assert record["notice_kind"] == "oauth_auth_unavailable"
        assert record["reason"] == "tos_violation"


@pytest.mark.asyncio
async def test_resilience_middleware_slow_or_cancelled_alert_does_not_delay_or_replace_original_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Off-critical-path background task: slow/hanging or cancelled alert never delays or replaces 403/503."""
    from langchain.agents.middleware.types import ModelResponse
    from ptc_agent.agent.middleware.model_resilience import ModelResilienceMiddleware

    async def _fake_sleep(delay: float, *args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", create_autospec(asyncio.sleep, side_effect=_fake_sleep))

    # 1) Slow/hanging alert on 403: awrap_model_call raises original 403 immediately
    #    while background task stays strongly referenced until done/cancelled.
    ag_client_403 = _make_antigravity_oauth_double(model_name="gemini-4-hydrogen-high-oauth")
    ban_exc = AntigravityApiError(
        "Antigravity API error 403: This service has been disabled in this account "
        "for violation of Terms of Service.",
        status=403,
    )
    mw_403 = ModelResilienceMiddleware(
        primary_name="gemini-4-hydrogen-high-oauth",
        primary_client=ag_client_403,
        max_retries=3,
        jitter=False,
    )
    alert_started = asyncio.Event()
    never_finish = asyncio.Event()

    async def _hanging_alert(**kwargs: Any) -> bool:
        alert_started.set()
        await never_finish.wait()
        return True

    async def _raise_403(_req: Any) -> ModelResponse:
        raise ban_exc

    ch._BACKGROUND_HEALTH_TASKS.clear()
    with (
        patch.object(ch, "record_account_ban", autospec=True, return_value=True),
        patch.object(ch, "send_model_unavailable_alert", autospec=True, side_effect=_hanging_alert),
    ):
        with pytest.raises(AntigravityApiError) as exc_info_403:
            await asyncio.wait_for(
                mw_403.awrap_model_call(_make_model_request(ag_client_403), _raise_403),
                timeout=0.5,
            )
        assert exc_info_403.value is ban_exc
        assert len(ch._BACKGROUND_HEALTH_TASKS) == 1
        bg_task = next(iter(ch._BACKGROUND_HEALTH_TASKS))
        await asyncio.wait_for(alert_started.wait(), timeout=0.5)
        bg_task.cancel()
        await _drain_health_tasks()
        assert bg_task not in ch._BACKGROUND_HEALTH_TASKS

    # 2) CancelledError inside background task on 503 exhaustion: original 503 still raised verbatim
    ag_client_503 = _make_antigravity_oauth_double(model_name="gemini-4-neon-high-oauth")
    mw_503 = ModelResilienceMiddleware(
        primary_name="gemini-4-neon-high-oauth",
        primary_client=ag_client_503,
        max_retries=2,
        jitter=False,
    )
    last_503: AntigravityApiError | None = None

    async def _raise_503(_req: Any) -> ModelResponse:
        nonlocal last_503
        last_503 = AntigravityApiError(
            "Antigravity API error 503: No capacity available for model gemini-4-neon-high on the server",
            status=503,
        )
        raise last_503

    async def _cancelled_alert(**kwargs: Any) -> bool:
        raise asyncio.CancelledError()

    with (
        patch.object(
            ch,
            "record_capacity_unavailable",
            autospec=True,
            return_value="dalton:capacity_unavailable:holder:antigravity-oauth:series:gemini-4-neon",
        ),
        patch.object(ch, "send_model_unavailable_alert", autospec=True, side_effect=_cancelled_alert),
    ):
        with pytest.raises(AntigravityApiError) as exc_info_503:
            await mw_503.awrap_model_call(_make_model_request(ag_client_503), _raise_503)
        assert exc_info_503.value is last_503
        await _drain_health_tasks()
        assert len(ch._BACKGROUND_HEALTH_TASKS) == 0


@pytest.mark.asyncio
async def test_muse_client_403_hanging_alert_raises_original_immediately_and_dedups_middleware() -> None:
    """Muse 403 runs record+alert off the critical path, raises original 403 immediately, and dedups middleware."""
    muse_403 = _StructuredApiError(
        "Error code: 403",
        status_code=403,
        body={
            "error": {
                "code": "client_attestation_denied",
                "message": "This API key is billed to a Muse Code subscription.",
                "type": "permission_error",
            }
        },
    )
    client = ChatMuseOpenAI(
        model="muse-spark-1.3",
        api_key="muse_hanging_alert_key",
        muse_user_id="user-muse-hang",
        muse_cred_user_id="holder-muse",
    )
    alert_started = asyncio.Event()
    never_finish = asyncio.Event()

    async def _hanging_alert(**kwargs: Any) -> bool:
        alert_started.set()
        await never_finish.wait()
        return True

    ch._BACKGROUND_HEALTH_TASKS.clear()
    with (
        patch.object(
            ChatMuseOpenAI.__mro__[1],
            "_agenerate",
            autospec=True,
            side_effect=muse_403,
        ),
        patch.object(ch, "record_account_ban", autospec=True, return_value=True),
        patch.object(ch, "send_model_unavailable_alert", autospec=True, side_effect=_hanging_alert),
    ):
        with pytest.raises(_StructuredApiError) as exc_info:
            await asyncio.wait_for(client._agenerate([]), timeout=0.5)
        assert exc_info.value is muse_403
        # Dedup marker set synchronously before raise so middleware does not schedule a second task
        assert getattr(muse_403, "_dalton_credential_health_recorded", False) is True
        assert ch.schedule_model_failure_health(muse_403, client=client, model_name="muse-spark-1.3") is None
        assert len(ch._BACKGROUND_HEALTH_TASKS) == 1
        bg_task = next(iter(ch._BACKGROUND_HEALTH_TASKS))
        await asyncio.wait_for(alert_started.wait(), timeout=0.5)
        bg_task.cancel()
        await _drain_health_tasks()
        assert len(ch._BACKGROUND_HEALTH_TASKS) == 0
