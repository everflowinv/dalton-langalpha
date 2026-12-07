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
