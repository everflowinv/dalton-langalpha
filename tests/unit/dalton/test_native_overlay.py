"""Unit tests for Dalton native_overlay.json, Antigravity client/OAuth, and Muse client (P0N.2, G5.2)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from src.dalton.llm.overlay import (
    NATIVE_OVERLAY_PATH,
    PINNED_OVERLAY_MODEL_KEYS,
    apply_model_overlay,
    load_dalton_meta,
    load_overlay_data,
)
from src.dalton.llm.providers import (
    ProviderDisabledError,
    build_dalton_client,
    ensure_provider_enabled,
    is_dalton_oauth_provider,
)
from src.dalton.llm.providers.antigravity import AntigravityApiError, ChatAntigravity
from src.dalton.llm.providers.antigravity.client import (
    _THOUGHT_SIGNATURES_KEY,
    _messages_to_gemini,
)
from src.dalton.llm.providers.antigravity.oauth import parse_callback_input
from src.dalton.llm.providers.muse import build_muse_client
from src.llms.llm import LLM, ModelConfig
from src.llms.pricing_utils import find_model_pricing

REPO_ROOT = Path(__file__).resolve().parents[3]


def test_native_overlay_does_not_collide_with_upstream():
    upstream_models = json.loads((REPO_ROOT / "src/llms/manifest/models.json").read_text(encoding="utf-8"))
    upstream_providers = json.loads((REPO_ROOT / "src/llms/manifest/providers.json").read_text(encoding="utf-8"))
    native = load_overlay_data(NATIVE_OVERLAY_PATH)
    assert native is not None

    native_models = native.get("models") or {}
    # DALTON-HOOK(llm-overlay): claude-fable-5-2{,-oauth} and gpt-6.2-{astra,sol}{,-oauth} graduated into
    # upstream; gemini-4-neon-{low,medium,high,xhigh}-oauth added; gemini-3.8-flash-{low,medium,high}-oauth,
    # gemini-3-flash-oauth, grok-4.3-oauth, gemini-4-argon-{low,medium,high}-oauth, and
    # gpt-oss-120b-medium-oauth removed; glm-5.4-plan and glm-5.4 added (31).
    assert len(native_models) == 31
    overlap = set(native_models) & set(upstream_models)
    # The Grok subscription keys are Dalton's pinned routes: upstream grew
    # same-named entries on its own grok-oauth (api.x.ai) line, and the
    # overlay intentionally overrides exactly those two (PINNED_OVERLAY_MODEL_KEYS).
    assert overlap <= PINNED_OVERLAY_MODEL_KEYS, f"Native overlay models collide with upstream: {overlap}"

    native_prov_cfg = (native.get("providers") or {}).get("provider_config") or {}
    overlap_prov = set(native_prov_cfg) & set(upstream_providers.get("provider_config") or {})
    assert not overlap_prov, f"Native overlay provider_config collides with upstream: {overlap_prov}"


def test_grok_oauth_keys_pinned_to_dalton_xai_line():
    """grok-4.7-oauth resolves to Dalton's xai-oauth + CLI
    proxy with subscription billing, never to upstream's grok-oauth line."""
    mc = ModelConfig()
    for key in ("grok-4.7-oauth",):
        entry = mc.get_model_config(key)
        assert entry is not None, f"{key} missing from merged config"
        assert entry.get("provider") == "xai-oauth", f"{key} provider={entry.get('provider')!r}"
        assert entry.get("model_id") == key.replace("-oauth", "")

    pinfo = mc.get_provider_info("xai-oauth")
    assert pinfo.get("base_url") == "https://cli-chat-proxy.grok.com/v1"
    assert pinfo.get("access_type") == "oauth"
    assert pinfo.get("billing") == "subscription"


def test_upstream_grok_oauth_models_hidden_in_dalton():
    """Upstream's grok-oauth (api.x.ai) models are retired for Dalton via the
    checked-in overlay: the four keys the manifest grew resolve to nothing,
    while the pinned key keeps riding the xai-oauth line."""
    mc = ModelConfig()
    for key in ("grok-4.3-oauth", "grok-4.5-oauth", "grok-4.6-oauth", "grok-build-oauth"):
        assert mc.get_model_config(key) is None, f"{key} should be retired for Dalton"
    # The pinned key is untouched by the retirement.
    for key in ("grok-4.7-oauth",):
        entry = mc.get_model_config(key)
        assert entry is not None and entry.get("provider") == "xai-oauth", key
    # The cash xAI models upstream also carries stay (same provider, BYOK).
    assert mc.get_model_config("grok-4.7") is not None


def test_grok_pin_enforced_over_hostile_entries():
    """Whatever else pre-seeds the merged config (an upstream same-named entry
    or a hostile runtime overlay), the checked-in native overlay has the last
    word on the pinned keys and drops retired grok-oauth entries."""
    llm_config: dict[str, Any] = {
        "grok-4.7-oauth": {"provider": "grok-oauth", "model_id": "grok-4.7"},
        "grok-4.3-oauth": {"provider": "grok-oauth", "model_id": "grok-4.3"},
    }
    apply_model_overlay(llm_config, {})
    for key in PINNED_OVERLAY_MODEL_KEYS:
        assert llm_config[key].get("provider") == "xai-oauth", f"{key} was repointed"
    assert "grok-4.3-oauth" not in llm_config


def test_every_native_overlay_model_resolves_provider_and_pricing_or_notional():
    mc = ModelConfig()
    dalton_meta = load_dalton_meta()
    native = load_overlay_data(NATIVE_OVERLAY_PATH) or {}

    for key, entry in (native.get("models") or {}).items():
        provider = entry.get("provider")
        assert provider, f"{key} missing provider"
        pinfo = mc.get_provider_info(provider)
        assert pinfo, f"{key}: provider {provider} not found in flat_providers"
        assert "sdk" in pinfo, f"{key}: provider {provider} missing sdk"

        meta = dalton_meta.get(key) or {}
        assert meta.get("family"), f"{key} missing dalton_meta.family"
        billing = meta.get("billing")
        assert billing in ("subscription", "cash"), f"{key} invalid billing={billing!r}"
        if billing == "cash":
            pricing = find_model_pricing(entry.get("model_id", key), provider=provider)
            assert pricing is not None, f"Cash model {key} must have a price card"
        else:
            has_notional = bool(meta.get("notional_ref") or meta.get("notional_pricing"))
            assert has_notional, f"Subscription model {key} must have notional_ref or notional_pricing"


def test_contributor_models_hidden_and_forbidden_for_roles():
    mc = ModelConfig()
    dalton_meta = load_dalton_meta()
    for key in ("muse-spark-1.3-contributor-oauth", "muse-wonder-full-1.0-contributor-oauth"):
        entry = mc.get_model_config(key)
        assert entry is not None
        assert entry.get("visible") is False
        assert dalton_meta.get(key, {}).get("forbidden_for_roles") is True


def test_collision_is_logged_and_ignored(caplog):
    llm_cfg = {"claude-opus-5-5": {"model_id": "original", "provider": "anthropic"}}
    manifest = {"provider_config": {"anthropic": {"sdk": "anthropic"}}, "models": {}}
    from src.dalton.llm.overlay import _merge_single_overlay

    fake_overlay = {
        "models": {"claude-opus-5-5": {"model_id": "hacked", "provider": "anthropic"}},
        "providers": {"provider_config": {"anthropic": {"sdk": "openai"}}},
    }
    with caplog.at_level("ERROR"):
        _merge_single_overlay(fake_overlay, "test", llm_cfg, manifest)
    assert llm_cfg["claude-opus-5-5"]["model_id"] == "original"
    assert manifest["provider_config"]["anthropic"]["sdk"] == "anthropic"
    assert any("collides" in rec.message for rec in caplog.records)


def test_build_antigravity_and_muse_clients_with_session_headers():
    ag_llm = LLM("gemini-4-hydrogen-low-oauth", api_key="fake-ag-token")
    ag_client = build_dalton_client(ag_llm, cache_key="thread-123")
    assert isinstance(ag_client, ChatAntigravity)
    assert ag_client.model == "gemini-4-hydrogen-low"

    muse_llm = LLM("muse-spark-1.3-oauth", api_key="fake-muse-token")
    muse_client = build_dalton_client(muse_llm, cache_key="thread-123")
    assert muse_client is not None
    # Fixed headers stay on default_headers; session headers are attached per request in extra_headers
    default_hdrs = getattr(muse_client, "default_headers", {}) or {}
    assert "x-tbh-session-id" not in default_hdrs
    payload = muse_client._get_request_payload("ping")
    headers = payload.get("extra_headers") or {}
    assert "x-tbh-session-id" in headers
    assert "x-meta-ai-gateway-session-id" in headers
    assert headers["x-tbh-session-id"] == headers["x-meta-ai-gateway-session-id"]


def test_oauth_dispatch_helpers():
    # The per-provider token getters are gone: every Dalton line serves through
    # the unified refresh protocol behind the subscription registry.
    from src.server.services.oauth_providers import SUBSCRIPTIONS

    assert is_dalton_oauth_provider("antigravity-oauth")
    assert is_dalton_oauth_provider("muse-oauth")
    assert is_dalton_oauth_provider("xai-oauth")
    assert not is_dalton_oauth_provider("codex-oauth")
    assert "antigravity-oauth" in SUBSCRIPTIONS
    assert "muse-oauth" in SUBSCRIPTIONS
    assert "xai-oauth" in SUBSCRIPTIONS


def test_provider_kill_switch(monkeypatch):
    monkeypatch.setenv("DALTON_DISABLED_PROVIDERS", "muse-oauth")
    with pytest.raises(ProviderDisabledError):
        ensure_provider_enabled("muse-oauth")
    with pytest.raises(ProviderDisabledError):
        LLM("muse-spark-1.3-oauth", api_key="fake-token").get_llm()


def test_antigravity_signatures_cleared_per_turn_and_reasoning_not_doubled():
    client = ChatAntigravity(model="gemini-4-hydrogen-low", api_key="fake")
    frame = {
        "response": {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"thought": True, "text": "thinking step", "thoughtSignature": "sig-turn-1"},
                            {"text": "final answer"},
                        ]
                    },
                    "finishReason": "STOP",
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 10,
                "candidatesTokenCount": 5,
                "thoughtsTokenCount": 7,
                "totalTokenCount": 22,
            },
        }
    }
    chunks = client._chunks_from_frame(frame)
    msg = client._final_message(chunks)
    # R6-4: reasoning_content must not be doubled when thought + text appear in the same frame
    assert msg.additional_kwargs["reasoning_content"] == "thinking step"
    assert msg.content == "final answer"
    assert msg.additional_kwargs[_THOUGHT_SIGNATURES_KEY] == ["sig-turn-1"]
    # R6-13: output_tokens includes thoughtsTokenCount (5 + 7 = 12)
    assert msg.usage_metadata["output_tokens"] == 12
    assert msg.usage_metadata["total_tokens"] == 22

    # R6-1: next turn on the same client instance must not retain turn 1's signatures
    monkeypatch_frames = [
        {
            "response": {
                "candidates": [
                    {
                        "content": {"parts": [{"text": "turn 2 answer"}]},
                        "finishReason": "STOP",
                    }
                ]
            }
        }
    ]
    client._stream_raw = lambda payload: iter(monkeypatch_frames)  # type: ignore[method-assign]
    res2 = client._generate([HumanMessage(content="hello")])
    msg2 = res2.generations[0].message
    assert _THOUGHT_SIGNATURES_KEY not in msg2.additional_kwargs


def test_antigravity_tool_message_resolves_name_from_ai_message():
    # R6-3: ToolMessage with name=None resolves function name via tool_call_id
    messages = [
        HumanMessage(content="check price"),
        AIMessage(
            content="",
            tool_calls=[{"name": "get_stock_price", "args": {"ticker": "META"}, "id": "call_abc123"}],
            additional_kwargs={_THOUGHT_SIGNATURES_KEY: ["sig-1"]},
        ),
        ToolMessage(content='{"price": 612.34}', tool_call_id="call_abc123"),
    ]
    _, contents = _messages_to_gemini(messages)
    assert len(contents) == 3
    fn_resp = contents[2]["parts"][0]["functionResponse"]
    assert fn_resp["name"] == "get_stock_price"
    assert fn_resp["response"] == {"price": 612.34}


def test_antigravity_api_error_carries_status_code():
    # R6-2: AntigravityApiError has status_code and SUBSCRIPTION_REQUIRED includes numeric status
    err = ChatAntigravity._error_from_status(
        403,
        json.dumps(
            {
                "error": {
                    "message": "no license",
                    "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "SUBSCRIPTION_REQUIRED"}],
                }
            }
        ),
    )
    assert isinstance(err, AntigravityApiError)
    assert err.status_code == 403
    assert "403" in str(err)


def test_antigravity_parse_callback_input():
    # R6-5 & R6-7: manual callback URL parser requires both code and state
    code, state, redirect_uri = parse_callback_input(
        "http://localhost:54321/callback?code=4/0AeanS0xyz&state=st_12345&scope=openid"
    )
    assert code == "4/0AeanS0xyz"
    assert state == "st_12345"
    assert redirect_uri == "http://localhost:54321/callback"

    with pytest.raises(ValueError, match="state"):
        parse_callback_input("http://localhost:54321/callback?code=4/0AeanS0xyz")


# ═══════════════════════════════════════════════════════════════════════════════
# Muse Code CLI 1.4.12 API Key Minting, UUIDv7 Headers, Brotli, Legacy & 401 Tests
# ═══════════════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_muse_headers_main_and_subagent_wire_transport_and_traceparent():
    import re
    import uuid
    import httpx
    from src.dalton.llm.providers.muse.client import (
        MUSE_CLI_USER_AGENT,
        build_muse_session_headers,
        derive_muse_uuid7,
    )
    from src.llms.llm import narrow_prompt_cache_key

    captured_requests: list[httpx.Request] = []

    sse_body = (
        'event: response.output_text.delta\n'
        'data: {"type":"response.output_text.delta","delta":"PONG"}\n\n'
        'event: response.completed\n'
        'data: {"type":"response.completed","response":{"id":"resp_1","object":"response","status":"completed",'
        '"output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"PONG"}]}],'
        '"usage":{"input_tokens":5,"output_tokens":1,"total_tokens":6}}}\n\n'
    )

    async def _mock_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=sse_body.encode("utf-8"),
        )

    transport = httpx.MockTransport(_mock_handler)
    async with httpx.AsyncClient(transport=transport) as async_http_client:
        muse_llm = LLM(
            "muse-spark-1.3-oauth",
            api_key="minted-muse-key",
            http_async_client=async_http_client,
        )
        main_client = build_muse_client(muse_llm, cache_key="thread-main-001")
        assert main_client.max_retries == 5

        # Fixed headers are on default_headers; session headers are NOT on default_headers
        fixed_headers = dict(main_client.default_headers or {})
        assert fixed_headers["User-Agent"] == MUSE_CLI_USER_AGENT
        assert "1.4.10" not in fixed_headers["User-Agent"]
        assert fixed_headers["x-client-id"] == "tbh:exec"
        assert fixed_headers["x-tbh-agent-role"] == "main"
        assert fixed_headers["x-tbh-contributor-mode"] == "0"
        assert "x-tbh-session-id" not in {k.lower() for k in fixed_headers}

        contrib_llm = LLM("muse-spark-1.3-contributor-oauth", api_key="minted-muse-key")
        contrib_client = build_muse_client(contrib_llm, cache_key="thread-main-001")
        assert (contrib_client.default_headers or {})["x-tbh-contributor-mode"] == "1"

        # 1. Fire main call through httpx.MockTransport and inspect actual wire headers
        await main_client.ainvoke([HumanMessage(content="ping")])
        assert len(captured_requests) == 1
        main_req = captured_requests[0]
        assert main_req.headers["user-agent"] == MUSE_CLI_USER_AGENT
        assert main_req.headers["x-client-id"] == "tbh:exec"
        assert main_req.headers["x-tbh-agent-role"] == "main"
        assert main_req.headers["x-tbh-contributor-mode"] == "0"

        main_session_id = main_req.headers["x-tbh-session-id"]
        assert uuid.UUID(main_session_id).version == 7
        assert main_req.headers["x-tbh-thread-id"] == main_session_id
        assert main_req.headers["x-meta-ai-gateway-session-id"] == main_session_id
        assert main_req.headers["x-tbh-root-session-id"] == main_session_id
        assert "x-tbh-parent-thread-id" not in main_req.headers
        assert derive_muse_uuid7("thread-main-001") == main_session_id

        tp1 = main_req.headers["traceparent"]
        m1 = re.fullmatch(r"00-([0-9a-f]{32})-([0-9a-f]{16})-01", tp1)
        assert m1 is not None, f"Invalid traceparent: {tp1}"
        assert m1.group(1) == main_session_id.replace("-", "")

        # 2. Subagent call via narrow_prompt_cache_key (shares parent's HTTP client):
        #    must send subagent session headers on the wire!
        sub_client = narrow_prompt_cache_key(main_client, "research")
        assert "x-tbh-session-id" not in {k.lower() for k in (sub_client.default_headers or {})}
        await sub_client.ainvoke([HumanMessage(content="sub-ping")])
        assert len(captured_requests) == 2
        sub_req = captured_requests[1]

        sub_session_id = sub_req.headers["x-tbh-session-id"]
        assert uuid.UUID(sub_session_id).version == 7
        assert sub_session_id != main_session_id
        assert sub_req.headers["x-tbh-thread-id"] == sub_session_id
        assert sub_req.headers["x-meta-ai-gateway-session-id"] == sub_session_id
        assert sub_req.headers["x-tbh-root-session-id"] == main_session_id
        assert sub_req.headers["x-tbh-parent-thread-id"] == main_session_id

        sub_tp = sub_req.headers["traceparent"]
        sub_m = re.fullmatch(r"00-([0-9a-f]{32})-([0-9a-f]{16})-01", sub_tp)
        assert sub_m is not None
        assert sub_m.group(1) == sub_session_id.replace("-", "")
        assert sub_m.group(2) != m1.group(2)

        # 3. Probe / keyless client (no cache_key): generates a fresh UUIDv7 per request
        probe_llm = LLM(
            "muse-spark-1.3-oauth",
            api_key="minted-muse-key",
            http_async_client=async_http_client,
        )
        probe_client = build_muse_client(probe_llm, cache_key=None)
        await probe_client.ainvoke([HumanMessage(content="probe-1")])
        await probe_client.ainvoke([HumanMessage(content="probe-2")])
        probe_req_1 = captured_requests[2]
        probe_req_2 = captured_requests[3]
        pid1 = probe_req_1.headers["x-tbh-session-id"]
        pid2 = probe_req_2.headers["x-tbh-session-id"]
        assert uuid.UUID(pid1).version == 7
        assert uuid.UUID(pid2).version == 7
        assert pid1 != pid2
        assert probe_req_1.headers["x-tbh-thread-id"] == pid1
        assert probe_req_1.headers["x-meta-ai-gateway-session-id"] == pid1
        assert probe_req_1.headers["x-tbh-root-session-id"] == pid1
        assert "x-tbh-parent-thread-id" not in probe_req_1.headers

    # 4. Nested subagent call: root stays main_session_id, parent is 1st-level subagent's thread-id
    nested_headers = build_muse_session_headers(
        "thread-main-001:research:leaf",
        root_cache_key="thread-main-001",
        parent_cache_key="thread-main-001:research",
        is_subagent=True,
    )
    leaf_id = nested_headers["x-tbh-session-id"]
    assert uuid.UUID(leaf_id).version == 7
    assert leaf_id not in (main_session_id, sub_session_id)
    assert nested_headers["x-tbh-root-session-id"] == main_session_id
    assert nested_headers["x-tbh-parent-thread-id"] == sub_session_id


def test_muse_mint_response_gzip_decoding():
    # The mint endpoint answers gzip when br is not advertised (httpx omits br without brotli installed).
    import gzip
    import httpx

    payload = {
        "api_key": "muse_br_minted_key_abc",
        "base_url": "https://api.meta.ai/v1",
        "is_subs_active": True,
        "subs_tier_name": "Max",
        "user_email": "researcher@dalton.test",
        "subs_usage": {
            "window": {"used_percent": 18.5, "window_duration_mins": 300, "resets_at": "2026-10-23T08:00:00Z"},
            "weekly": {"used_percent": 42.0, "resets_at": "2026-10-27T00:00:00Z"},
            "tier": "Max",
        },
    }
    raw_json = json.dumps(payload).encode("utf-8")
    compressed = gzip.compress(raw_json)
    assert compressed != raw_json

    resp = httpx.Response(
        200,
        headers={"content-encoding": "gzip", "content-type": "application/json"},
        content=compressed,
    )
    assert resp.json() == payload


@pytest.mark.asyncio
async def test_muse_poll_mints_api_key_and_caches_metadata(monkeypatch: pytest.MonkeyPatch):
    from datetime import datetime, timezone
    from unittest.mock import create_autospec, patch
    import gzip
    import httpx
    import redis.asyncio as aioredis
    import src.dalton.app.oauth_native as oauth_native_mod
    import src.dalton.llm.providers.muse.oauth as muse_oauth_mod
    from src.utils.cache.redis_cache import RedisCacheClient

    mint_response_payload = {
        "api_key": "minted_muse_api_key_xyz",
        "base_url": "https://api.meta.ai/v1",
        "has_payment_method": True,
        "require_payment": False,
        "is_subs_active": True,
        "can_subscribe": False,
        "show_subs_upsell": False,
        "user_full_name": "Dalton Analyst",
        "user_email": "analyst@dalton.test",
        "user_avatar_url": "https://example.com/a.png",
        "payment_method": "card",
        "action_url": None,
        "subs_tier_id": "tier_pro",
        "subs_tier_name": "Pro",
        "is_subs_upgrade_available": True,
        "subs_usage": {
            "window": {"used_percent": 12.0, "window_duration_mins": 300, "resets_at": "2026-10-23T09:00:00Z"},
            "weekly": {"used_percent": 34.5, "resets_at": "2026-10-28T00:00:00Z"},
            "tier": "Pro",
        },
    }
    compressed_mint_body = gzip.compress(
        json.dumps(mint_response_payload).encode("utf-8")
    )

    recorded_requests: list[tuple[str, dict, Any]] = []

    async def _fake_post(self, url: str, *, data: Any = None, json: Any = None, headers: Any = None, **kwargs: Any) -> httpx.Response:
        recorded_requests.append((url, dict(headers or {}), data if data is not None else json))
        if url == muse_oauth_mod.MUSE_TOKEN_URL:
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                json={"access_token": "transient_oauth_access_token_do_not_persist", "token_type": "Bearer"},
            )
        if url == muse_oauth_mod.MUSE_MINT_KEY_URL:
            return httpx.Response(
                200,
                headers={"content-encoding": "gzip", "content-type": "application/json"},
                content=compressed_mint_body,
            )
        raise AssertionError(f"Unexpected URL: {url}")

    monkeypatch.setattr(
        httpx.AsyncClient,
        "post",
        create_autospec(httpx.AsyncClient.post, side_effect=_fake_post),
    )

    upserted_calls: list[dict] = []

    async def _capture_upsert(**kwargs):
        upserted_calls.append(kwargs)

    monkeypatch.setattr(
        muse_oauth_mod,
        "upsert_oauth_tokens",
        create_autospec(muse_oauth_mod.upsert_oauth_tokens, side_effect=_capture_upsert),
    )
    monkeypatch.setattr(
        muse_oauth_mod,
        "invalidate_oauth_active_cache",
        create_autospec(muse_oauth_mod.invalidate_oauth_active_cache, return_value=None),
    )
    monkeypatch.setattr(
        muse_oauth_mod,
        "_record_provider_event_safe",
        create_autospec(muse_oauth_mod._record_provider_event_safe, return_value=None),
    )

    # The poll now saves inside the unified connection lock; the lock is
    # Postgres-side and stays out of this unit harness (the save itself is
    # captured below).
    from contextlib import asynccontextmanager

    import src.server.database.oauth_tokens as oauth_tokens_db_mod

    @asynccontextmanager
    async def _null_connection_change(user_id, provider):
        yield None

    # The poll imports the lock inside the function, so the source module's
    # binding is the one to replace.
    monkeypatch.setattr(oauth_tokens_db_mod, "connection_change", _null_connection_change)

    redis_store: dict[str, tuple[str, int | None]] = {
        "oauth:muse:device:user-1": (json.dumps({"device_code": "dev_code_123"}), 600),
    }
    fake_cache = create_autospec(RedisCacheClient, instance=True)
    fake_cache.enabled = True
    fake_redis_client = create_autospec(aioredis.Redis, instance=True)

    async def _r_get(name: str):
        item = redis_store.get(name)
        return item[0] if item else None

    async def _r_set(name: str, value: Any, ex: int | None = None, **kwargs: Any):
        redis_store[name] = (str(value), ex)
        return True

    async def _r_del(*names: str):
        for n in names:
            redis_store.pop(n, None)
        return 1

    fake_redis_client.get.side_effect = _r_get
    fake_redis_client.set.side_effect = _r_set
    fake_redis_client.delete.side_effect = _r_del
    fake_cache.client = fake_redis_client

    with patch(
        "src.utils.cache.redis_cache.get_cache_client",
        autospec=True,
        return_value=fake_cache,
    ):
        poll_resp = await oauth_native_mod.muse_device_poll(user_id="user-1")
    assert poll_resp["success"] is True

    # Verify both step 3 (device token) and step 4 (mint_api_key) were called
    assert len(recorded_requests) == 2
    mint_url, mint_headers, mint_body = recorded_requests[1]
    assert mint_url == "https://api.meta.ai/muse-code/key"
    assert mint_headers["Authorization"] == "Bearer transient_oauth_access_token_do_not_persist"
    assert mint_headers["x-api-version"] == "1.0.0"
    assert mint_headers["user-agent"] == "muse-build/0.1.0"
    assert mint_body == {"onboard": False}

    # Verify upsert_oauth_tokens stored the minted api_key (NOT the transient access_token)
    assert len(upserted_calls) == 1
    saved = upserted_calls[0]
    assert saved["user_id"] == "user-1"
    assert saved["provider"] == "muse-oauth"
    assert saved["access_token"] == "minted_muse_api_key_xyz"
    assert "transient_oauth_access_token_do_not_persist" not in str(saved)
    assert saved["refresh_token"] == ""
    assert saved["account_id"] == muse_oauth_mod.MUSE_API_KEY_ACCOUNT_ID
    assert saved["plan_type"] == "Pro"
    assert saved["email"] == "analyst@dalton.test"
    days_out = (saved["expires_at"] - datetime.now(timezone.utc)).days
    assert days_out >= 360

    # Verify Redis cached base_url and subs_usage with 1-day TTL (and no invalidation flags)
    meta_raw, ttl = redis_store["oauth:muse:meta:user-1"]
    assert ttl == 86400
    meta = json.loads(meta_raw)
    assert meta["base_url"] == "https://api.meta.ai/v1"
    assert meta["is_subs_active"] is True
    assert meta["subs_tier_name"] == "Pro"
    assert meta["subs_usage"]["window"]["used_percent"] == 12.0
    assert meta["subs_usage"]["weekly"]["used_percent"] == 34.5
    assert "key_fp" not in meta


@pytest.mark.asyncio
async def test_muse_mint_failure_aborts_connection_and_never_echoes_upstream_body(monkeypatch: pytest.MonkeyPatch, caplog):
    from unittest.mock import create_autospec, patch
    import httpx
    import redis.asyncio as aioredis
    from fastapi import HTTPException
    import src.dalton.app.oauth_native as oauth_native_mod
    import src.dalton.llm.providers.muse.oauth as muse_oauth_mod
    from src.utils.cache.redis_cache import RedisCacheClient

    secret_oauth_token = "secret_oauth_token_never_leak_999"
    upstream_token_like = "EAA_upstream_token_like_secret_778899"

    async def _fake_post_fail(self, url: str, *, data: Any = None, json: Any = None, headers: Any = None, **kwargs: Any) -> httpx.Response:
        if url == muse_oauth_mod.MUSE_TOKEN_URL:
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                json={"access_token": secret_oauth_token, "token_type": "Bearer"},
            )
        return httpx.Response(
            403,
            headers={"content-type": "application/json"},
            json={
                "error": "invalid_grant",
                "error_description": f"Token {upstream_token_like} rejected by gateway",
                "message": f"Subscription required for {upstream_token_like}",
            },
        )

    monkeypatch.setattr(
        httpx.AsyncClient,
        "post",
        create_autospec(httpx.AsyncClient.post, side_effect=_fake_post_fail),
    )

    upsert_spy = create_autospec(muse_oauth_mod.upsert_oauth_tokens, return_value=None)
    monkeypatch.setattr(muse_oauth_mod, "upsert_oauth_tokens", upsert_spy)

    fake_cache = create_autospec(RedisCacheClient, instance=True)
    fake_cache.enabled = True
    fake_redis_client = create_autospec(aioredis.Redis, instance=True)

    async def _r_get(name: str):
        return json.dumps({"device_code": "dev_code_fail"})

    async def _r_del(*names: str):
        return 1

    fake_redis_client.get.side_effect = _r_get
    fake_redis_client.delete.side_effect = _r_del
    fake_cache.client = fake_redis_client

    with patch(
        "src.utils.cache.redis_cache.get_cache_client",
        autospec=True,
        return_value=fake_cache,
    ):
        with pytest.raises(HTTPException) as exc_info:
            await oauth_native_mod.muse_device_poll(user_id="user-fail")

    assert exc_info.value.status_code == 400
    detail_str = str(exc_info.value.detail)
    assert "换发失败" in detail_str
    assert "HTTP 403: invalid_grant" in detail_str
    assert secret_oauth_token not in detail_str
    assert upstream_token_like not in detail_str
    assert secret_oauth_token not in caplog.text
    assert upstream_token_like not in caplog.text
    upsert_spy.assert_not_called()


@pytest.mark.asyncio
async def test_mark_muse_key_invalid_if_current_atomic_sql():
    from contextlib import asynccontextmanager
    from unittest.mock import create_autospec, patch
    from psycopg import AsyncConnection, AsyncCursor
    import src.dalton.database.muse_tokens as muse_tokens_mod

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

    @asynccontextmanager
    async def _cursor_cm(*args: Any, **kwargs: Any):
        yield cur

    conn = create_autospec(AsyncConnection, instance=True)
    conn.cursor.side_effect = _cursor_cm

    @asynccontextmanager
    async def _get_db_conn():
        yield conn

    with (
        patch.object(
            muse_tokens_mod,
            "get_db_connection",
            autospec=True,
            side_effect=_get_db_conn,
        ),
        patch.object(
            muse_tokens_mod,
            "get_encryption_key",
            autospec=True,
            return_value="enc-secret-key",
        ),
    ):
        ok = await muse_tokens_mod.mark_muse_key_invalid_if_current("cred-user-1", "failed-key-xyz")
        assert ok is True
        assert len(executed) == 1
        sql, params = executed[0]
        assert "UPDATE user_oauth_tokens" in sql
        assert "SET account_id = 'muse-api-key:invalid', updated_at = NOW()" in sql
        assert "WHERE user_id = %s AND provider = 'muse-oauth'" in sql
        assert "AND pgp_sym_decrypt(access_token, %s) = %s" in sql
        assert "expires_at" not in sql
        assert params == ("cred-user-1", "enc-secret-key", "failed-key-xyz")

        cur.rowcount = 0
        ok_stale = await muse_tokens_mod.mark_muse_key_invalid_if_current("cred-user-1", "stale-key")
        assert ok_stale is False


@pytest.mark.asyncio
async def test_muse_reconnected_new_key_not_invalidated_by_stale_401_and_empty_key_noop():
    from unittest.mock import patch
    import src.dalton.database.muse_tokens as muse_tokens_mod
    import src.dalton.llm.providers.muse.oauth as muse_oauth_mod

    old_key = "muse_old_api_key_before_reconnect"
    new_key = "muse_new_api_key_after_reconnect"

    # Pin operator -> credential holder so the test holds under team sharing too.
    with (
        patch(
            "src.dalton.credentials.credential_user_id",
            autospec=True,
            side_effect=lambda uid: f"holder:{uid}",
        ),
        patch.object(
            muse_tokens_mod,
            "mark_muse_key_invalid_if_current",
            autospec=True,
            side_effect=lambda cred_uid, key: key == new_key,
        ) as atomic_update_mock,
        patch.object(
            muse_oauth_mod,
            "invalidate_oauth_active_cache",
            autospec=True,
            return_value=None,
        ) as invalidate_cache_mock,
        patch.object(
            muse_oauth_mod,
            "_record_provider_event_safe",
            autospec=True,
            return_value=None,
        ) as record_event_mock,
    ):
        # 1. Empty api_key returns immediately without calling the DB
        res_empty = await muse_oauth_mod.mark_muse_token_invalid("user-race", "")
        assert res_empty is False
        atomic_update_mock.assert_not_called()
        invalidate_cache_mock.assert_not_called()
        record_event_mock.assert_not_called()

        # 2. Interleaved reconnect + stale 401: atomic update returns False for old_key -> no event, no cache invalidation
        res_stale = await muse_oauth_mod.mark_muse_token_invalid("user-race", old_key, reason="invalid_api_key")
        assert res_stale is False
        atomic_update_mock.assert_called_once_with("holder:user-race", old_key)
        invalidate_cache_mock.assert_not_called()
        record_event_mock.assert_not_called()

        # 3. Current key 401: atomic update returns True -> invalidates active cache and records auth_expired event
        res_current = await muse_oauth_mod.mark_muse_token_invalid("user-race", new_key, reason="invalid_api_key")
        assert res_current is True
        assert atomic_update_mock.call_count == 2
        invalidate_cache_mock.assert_called_once_with("holder:user-race")
        record_event_mock.assert_called_once()


@pytest.mark.asyncio
async def test_muse_legacy_unminted_token_rejected_and_status_shows_usage_and_reconnect(monkeypatch: pytest.MonkeyPatch):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import create_autospec
    import src.dalton.llm.providers.muse.oauth as muse_oauth_mod
    import src.dalton.services.provider_status as ps_mod
    import src.server.database.oauth_tokens as oauth_db

    real_get_oauth_connection = oauth_db.get_oauth_connection
    real_get_muse_cached_meta = muse_oauth_mod.get_muse_cached_meta

    # 1. Legacy token (saved at 05:38 without mint_api_key marker -> account_id == "")
    legacy_row = {
        "access_token": "legacy_raw_oauth_access_token",
        "refresh_token": "",
        "account_id": "",
        "email": None,
        "plan_type": "muse",
        "expires_at": datetime.now(timezone.utc) + timedelta(hours=1),
    }
    monkeypatch.setattr(
        muse_oauth_mod,
        "get_oauth_tokens",
        create_autospec(muse_oauth_mod.get_oauth_tokens, return_value=legacy_row),
    )
    monkeypatch.setattr(
        muse_oauth_mod,
        "get_muse_cached_meta",
        create_autospec(real_get_muse_cached_meta, return_value=None),
    )
    monkeypatch.setattr(
        muse_oauth_mod,
        "_record_provider_event_safe",
        create_autospec(muse_oauth_mod._record_provider_event_safe, return_value=None),
    )

    valid_tok = await muse_oauth_mod.get_valid_token("user-legacy")
    assert valid_tok is None

    # 2. Provider status page with legacy token -> configured=False and warning prompts "请重新连接 Muse"
    monkeypatch.setattr(
        oauth_db,
        "get_oauth_connection",
        create_autospec(
            real_get_oauth_connection,
            return_value={"account_id": "", "email": None, "plan_type": "muse"},
        ),
    )
    monkeypatch.setattr(
        ps_mod,
        "_fetch_usage_stats_24h",
        create_autospec(ps_mod._fetch_usage_stats_24h, return_value={}),
    )
    monkeypatch.setattr(
        ps_mod,
        "list_recent_provider_events",
        create_autospec(ps_mod.list_recent_provider_events, return_value=[]),
    )
    monkeypatch.setattr(
        ps_mod,
        "count_provider_errors_24h",
        create_autospec(ps_mod.count_provider_errors_24h, return_value=0),
    )
    monkeypatch.setattr(
        ps_mod,
        "get_last_refresh_event",
        create_autospec(ps_mod.get_last_refresh_event, return_value=None),
    )

    status_legacy = await ps_mod.get_providers_status(user_id="user-legacy")
    muse_legacy_row = next(p for p in status_legacy["providers"] if p["provider"] == "muse-oauth")
    assert muse_legacy_row["configured"] is False
    assert muse_legacy_row["credential"].get("reconnect_required") is True
    assert any("请重新连接 Muse" in w["message"] for w in muse_legacy_row["warnings"])

    # 3. Provider status page with valid minted key & cached mint response -> shows subscription & usage
    cached_meta = {
        "base_url": "https://api.meta.ai/v1",
        "is_subs_active": True,
        "subs_tier_name": "Pro",
        "subs_usage": {
            "window": {"used_percent": 25.0, "window_duration_mins": 300, "resets_at": "2026-10-23T12:00:00Z"},
            "weekly": {"used_percent": 60.5, "resets_at": "2026-10-29T00:00:00Z"},
            "tier": "Pro",
        },
    }
    monkeypatch.setattr(
        oauth_db,
        "get_oauth_connection",
        create_autospec(
            real_get_oauth_connection,
            return_value={
                "account_id": muse_oauth_mod.MUSE_API_KEY_ACCOUNT_ID,
                "email": "analyst@dalton.test",
                "plan_type": "Pro",
            },
        ),
    )
    monkeypatch.setattr(
        muse_oauth_mod,
        "get_muse_cached_meta",
        create_autospec(real_get_muse_cached_meta, return_value=cached_meta),
    )

    status_active = await ps_mod.get_providers_status(user_id="user-active")
    muse_active_row = next(p for p in status_active["providers"] if p["provider"] == "muse-oauth")
    assert muse_active_row["configured"] is True
    assert muse_active_row["is_subs_active"] is True
    assert muse_active_row["subs_tier_name"] == "Pro"
    assert muse_active_row["subs_usage"]["window"]["used_percent"] == 25.0
    assert muse_active_row["subs_usage"]["window"]["resets_at"] == "2026-10-23T12:00:00Z"
    assert muse_active_row["subs_usage"]["weekly"]["used_percent"] == 60.5
    assert muse_active_row["subs_usage"]["weekly"]["resets_at"] == "2026-10-29T00:00:00Z"


@pytest.mark.asyncio
async def test_muse_401_invalid_api_key_classified_as_auth_expired_and_outer_complete_does_not_remark(monkeypatch: pytest.MonkeyPatch):
    from unittest.mock import create_autospec, patch
    from harness.config.agent import CredentialSource
    from src.server.services.llm.user_models import ModelSource
    import src.dalton.llm.complete as complete_mod
    from src.dalton.llm.providers.muse.client import (
        ChatMuseOpenAI,
        MuseAuthExpiredError,
        is_muse_auth_expired_error,
    )
    import src.dalton.llm.providers.muse.oauth as muse_oauth_mod
    import src.dalton.services.provider_status as ps_mod
    import src.server.services.llm.clients as llm_clients_mod

    class _Structured401Error(RuntimeError):
        def __init__(self) -> None:
            super().__init__("Authentication failed")
            self.status_code = 401
            self.body = {"error": {"code": "invalid_api_key", "message": "Invalid API key"}}

    class _Non401SubstringError(RuntimeError):
        def __init__(self) -> None:
            super().__init__("upstream gateway 401 unauthorized text on api.meta.ai muse")
            self.status_code = 403
            self.body = {"error": {"code": "permission_denied"}}
            self.error_kind = "auth_expired"

    # Strict check: 403 or error_kind=="auth_expired" without 401/invalid_api_key must NOT match
    assert is_muse_auth_expired_error(_Structured401Error()) is True
    assert is_muse_auth_expired_error(_Non401SubstringError()) is False

    # ChatMuseOpenAI._handle_muse_401 is the ONLY caller of mark_muse_token_invalid,
    # and attaches 16-char failed_key_fp (never raw key) to MuseAuthExpiredError
    secret_key = "muse_client_secret_key_for_401_test"
    real_client = ChatMuseOpenAI(
        model="muse-spark-1.3",
        api_key=secret_key,
        muse_user_id="user-1",
    )
    with patch(
        "src.dalton.llm.providers.muse.client.mark_muse_token_invalid",
        autospec=True,
        return_value=True,
    ) as client_mark_mock:
        with pytest.raises(MuseAuthExpiredError) as exc_info:
            await real_client._handle_muse_401(_Structured401Error())
        client_mark_mock.assert_called_once_with("user-1", secret_key, reason="invalid_api_key")
        assert len(exc_info.value.failed_key_fp) == 16
        assert exc_info.value.failed_key_fp == muse_oauth_mod._muse_key_fp(secret_key)
        assert secret_key not in str(exc_info.value)
        assert secret_key not in exc_info.value.failed_key_fp

    # Outer dalton_complete and probe_provider receiving MuseAuthExpiredError must NOT call mark_muse_token_invalid again
    failing_client = create_autospec(ChatMuseOpenAI, instance=True)
    failing_client.ainvoke.side_effect = MuseAuthExpiredError(
        failed_key_fp=muse_oauth_mod._muse_key_fp(secret_key),
    )

    monkeypatch.setattr(
        complete_mod,
        "inspect_journal_state",
        create_autospec(complete_mod.inspect_journal_state, return_value=("proceed", None)),
    )
    monkeypatch.setattr(
        complete_mod,
        "claim_journal_invocation",
        create_autospec(complete_mod.claim_journal_invocation, return_value=("proceed", {"attempt": 1})),
    )
    monkeypatch.setattr(
        complete_mod,
        "complete_journal_failed",
        create_autospec(complete_mod.complete_journal_failed, return_value=None),
    )
    monkeypatch.setattr(
        complete_mod,
        "record_provider_event",
        create_autospec(complete_mod.record_provider_event, return_value=None),
    )
    monkeypatch.setattr(
        ps_mod,
        "record_provider_event",
        create_autospec(ps_mod.record_provider_event, return_value=None),
    )
    monkeypatch.setattr(
        llm_clients_mod,
        "resolve_model_client",
        create_autospec(
            llm_clients_mod.resolve_model_client,
            return_value=llm_clients_mod.ResolvedClient(
                failing_client,
                ModelSource.SYSTEM,
                CredentialSource.OAUTH,
            ),
        ),
    )

    with patch(
        "src.dalton.llm.providers.muse.oauth.mark_muse_token_invalid",
        autospec=True,
    ) as outer_mark_mock:
        muse_probe = await ps_mod.probe_provider("muse-oauth", user_id="user-1", model="muse-spark-1.3-oauth")
        assert muse_probe["ok"] is False
        assert muse_probe["error_kind"] == "auth_expired"
        assert "请重新连接 Muse" in muse_probe["message"]
        assert outer_mark_mock.call_count == 0

    # Non-Muse provider (xai) 401 -> remains http_401, unaffected
    failing_client.ainvoke.side_effect = _Structured401Error()
    monkeypatch.setattr(
        complete_mod,
        "_check_cash_budget_admission",
        create_autospec(complete_mod._check_cash_budget_admission, return_value=(True, None, None)),
    )
    xai_probe = await ps_mod.probe_provider("xai", user_id="user-1", model="grok-4.7")
    assert xai_probe["ok"] is False
    assert xai_probe["error_kind"] == "http_401"


@pytest.mark.asyncio
async def test_glm_coding_models_overlay_provider_and_httpx_mock_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import anthropic
    import httpx
    from langchain_anthropic import ChatAnthropic
    from src.llms.llm import create_llm

    monkeypatch.setattr(LLM, "_model_config", None)
    mc = ModelConfig()
    dalton_meta = load_dalton_meta()

    for key, expected_id, expected_modalities in (
        ("glm-5.3-plan", "glm-5.3", ["text"]),
        ("glm-5.3-flash-plan", "glm-5.3-flash", ["text", "image", "pdf"]),
    ):
        cfg = mc.get_model_config(key)
        assert cfg is not None
        assert cfg["provider"] == "z-ai-cn-coding"
        assert cfg["model_id"] == expected_id
        assert cfg["context"] == 1000000
        assert cfg["input_modalities"] == expected_modalities
        assert cfg["parameters"]["max_tokens"] == 128000
        assert cfg["parameters"]["thinking"] == {"type": "enabled"}
        assert "extra_body" not in cfg["parameters"]
        assert cfg["reasoning"] == {
            "efforts": ["low", "high", "max"],
            "default": "low",
            "write": "parameters.output_config.effort",
            "on": {"parameters.thinking.type": "enabled"},
        }

        meta = dalton_meta.get(key) or {}
        assert meta == {
            "family": "zai-glm",
            "billing": "subscription",
            "notional_ref": f"{expected_id}-cn",
            "tool_calling": True,
        }

    pinfo = mc.get_provider_info("z-ai-cn-coding")
    assert pinfo["sdk"] == "anthropic"
    assert pinfo["base_url"] == "https://open.bigmodel.cn/api/anthropic"
    assert pinfo["env_key"] == "ZAI_CN_CODING_API_KEY"
    assert pinfo["access_type"] == "coding_plan"

    # Platform key resolution from .env (ZAI_CN_CODING_API_KEY) without BYOK, intercepted by httpx.MockTransport
    dummy_token = "unit-test-zai-coding-token"
    monkeypatch.setenv("ZAI_CN_CODING_API_KEY", dummy_token)
    client = create_llm("glm-5.3-plan")
    assert isinstance(client, ChatAnthropic)
    assert client.model == "glm-5.3"
    assert client.anthropic_api_url == "https://open.bigmodel.cn/api/anthropic"

    captured_requests: list[httpx.Request] = []

    def _make_sse(text: str, in_tok: int = 12, out_tok: int = 6) -> bytes:
        events = [
            (
                "message_start",
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_glm_test_01",
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": "glm-5.3",
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {
                            "input_tokens": in_tok,
                            "output_tokens": 0,
                            "cache_creation_input_tokens": 0,
                            "cache_read_input_tokens": 0,
                        },
                    },
                },
            ),
            (
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "thinking", "thinking": ""},
                },
            ),
            (
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "thinking_delta", "thinking": "checking ping"},
                },
            ),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            (
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 1,
                    "content_block": {"type": "text", "text": ""},
                },
            ),
            (
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 1,
                    "delta": {"type": "text_delta", "text": text},
                },
            ),
            ("content_block_stop", {"type": "content_block_stop", "index": 1}),
            (
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"input_tokens": in_tok, "output_tokens": out_tok},
                },
            ),
            ("message_stop", {"type": "message_stop"}),
        ]
        return "".join(
            f"event: {ev}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
            for ev, data in events
        ).encode("utf-8")

    async def _handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_make_sse("PONG", in_tok=12, out_tok=6),
        )

    mock_http = httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        base_url="https://open.bigmodel.cn/api/anthropic",
    )
    client.__dict__["_async_client"] = anthropic.AsyncAnthropic(
        api_key=dummy_token,
        base_url="https://open.bigmodel.cn/api/anthropic",
        http_client=mock_http,
    )
    try:
        resp = await client.ainvoke([HumanMessage(content="ping")])
    finally:
        await mock_http.aclose()

    assert len(captured_requests) == 1
    req = captured_requests[0]
    assert str(req.url) == "https://open.bigmodel.cn/api/anthropic/v1/messages"
    assert "open.bigmodel.cn/api/anthropic" in str(req.url)
    assert req.headers.get("x-api-key") == dummy_token
    body = json.loads(req.content.decode("utf-8"))
    assert body["model"] == "glm-5.3"
    assert body["thinking"] == {"type": "enabled"}
    assert body["output_config"] == {"effort": "low"}
    assert resp.usage_metadata["input_tokens"] == 12
    assert resp.usage_metadata["output_tokens"] == 6


@pytest.mark.asyncio
async def test_glm_coding_plan_only_accepts_own_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify z-ai-cn-coding only accepts its own BYOK key or ZAI_CN_CODING_API_KEY env var,
    never falling back to parent z-ai-cn or sibling variants."""
    from unittest.mock import create_autospec
    from langchain_anthropic import ChatAnthropic
    from harness.config.agent import CredentialSource
    import src.server.database.api_keys as api_keys_mod
    import src.server.services.llm.user_models as user_models_mod
    from src.llms.llm import LLM, MissingProviderKeyError, create_llm
    from src.server.services.llm.byok import byok_candidates
    from src.server.services.llm.clients import (
        resolve_byok_llm_client,
        resolve_model_client,
    )

    monkeypatch.setattr(LLM, "_model_config", None)
    mc = LLM.get_model_config()

    # Candidate walk for coding_plan variant is strictly isolated to its own slug
    assert byok_candidates("z-ai-cn-coding", mc) == ["z-ai-cn-coding"]
    # Non-coding-plan parent still walks its family
    assert "z-ai" in byok_candidates("z-ai-cn", mc)

    monkeypatch.setattr(
        user_models_mod,
        "get_custom_model_config",
        create_autospec(user_models_mod.get_custom_model_config, return_value=None),
    )

    parent_token = "parent-zai-cn-cash-token"
    own_byok_token = "own-zai-cn-coding-byok-token"
    env_coding_token = "env-zai-cn-coding-token"
    orig_get_byok = api_keys_mod.get_byok_configs_for_providers

    # Case 1: Parent z-ai-cn has BYOK key, z-ai-cn-coding has none, env is unset -> no client / unconfigured
    monkeypatch.delenv("ZAI_CN_CODING_API_KEY", raising=False)

    async def _byok_only_parent(user_id: str, providers: list[str]) -> dict:
        store = {"z-ai-cn": {"api_key": parent_token, "base_url": None}}
        return {p: store[p] for p in providers if p in store}

    monkeypatch.setattr(
        api_keys_mod,
        "get_byok_configs_for_providers",
        create_autospec(
            orig_get_byok,
            side_effect=_byok_only_parent,
        ),
    )

    byok_client = await resolve_byok_llm_client("u-glm", "glm-5.3-plan", True)
    assert byok_client is None

    rc_unconfigured = await resolve_model_client(
        "u-glm",
        "glm-5.3-plan",
        is_byok=True,
        allow_platform_fallback=True,
    )
    assert rc_unconfigured.client is None
    assert rc_unconfigured.credential_source == CredentialSource.NONE

    with pytest.raises(MissingProviderKeyError):
        create_llm("glm-5.3-plan")

    # Case 2: z-ai-cn-coding has its own BYOK key -> uses its own BYOK key
    async def _byok_own_and_parent(user_id: str, providers: list[str]) -> dict:
        store = {
            "z-ai-cn": {"api_key": parent_token, "base_url": None},
            "z-ai-cn-coding": {"api_key": own_byok_token, "base_url": None},
        }
        return {p: store[p] for p in providers if p in store}

    monkeypatch.setattr(
        api_keys_mod,
        "get_byok_configs_for_providers",
        create_autospec(
            orig_get_byok,
            side_effect=_byok_own_and_parent,
        ),
    )

    rc_own_byok = await resolve_model_client(
        "u-glm",
        "glm-5.3-plan",
        is_byok=True,
        allow_platform_fallback=True,
    )
    assert isinstance(rc_own_byok.client, ChatAnthropic)
    assert rc_own_byok.credential_source == CredentialSource.BYOK
    assert rc_own_byok.client.anthropic_api_key.get_secret_value() == own_byok_token
    assert rc_own_byok.client.anthropic_api_url == "https://open.bigmodel.cn/api/anthropic"

    # Case 3: Only env ZAI_CN_CODING_API_KEY is set (even if parent z-ai-cn has a BYOK key) -> uses env key
    monkeypatch.setattr(
        api_keys_mod,
        "get_byok_configs_for_providers",
        create_autospec(
            orig_get_byok,
            side_effect=_byok_only_parent,
        ),
    )
    monkeypatch.setenv("ZAI_CN_CODING_API_KEY", env_coding_token)

    rc_env = await resolve_model_client(
        "u-glm",
        "glm-5.3-plan",
        is_byok=True,
        allow_platform_fallback=True,
    )
    assert isinstance(rc_env.client, ChatAnthropic)
    assert rc_env.credential_source == CredentialSource.PLATFORM
    assert rc_env.client.anthropic_api_key.get_secret_value() == env_coding_token
    assert rc_env.client.anthropic_api_url == "https://open.bigmodel.cn/api/anthropic"


def test_muse_ember_registration_metadata_and_role_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify Muse Ember 1.0 registration, metadata, reasoning efforts, role policy, and unchanged defaults."""
    from src.dalton.llm.role_policy import (
        _load_default_agent_config,
        check_roles,
        family_of,
        is_forbidden_for_roles,
        is_text_only,
    )

    monkeypatch.setattr(LLM, "_model_config", None)
    mc = ModelConfig()

    entry = mc.get_model_config("muse-ember-1.0-oauth")
    assert entry is not None
    assert entry["model_id"] == "muse-ember-1.0"
    assert entry["provider"] == "muse-oauth"
    assert entry["display_name"] == "Muse Ember 1.0"
    assert entry["visible"] is True
    assert entry["context"] == 1048576
    assert entry["input_modalities"] == ["text", "image"]
    assert "speed" not in entry
    assert "intelligence" not in entry

    params = entry.get("parameters") or {}
    assert params["max_tokens"] == 524288
    assert params["reasoning"] == {"summary": "auto"}
    assert params["include"] == ["reasoning.encrypted_content"]
    assert params["store"] is False

    reasoning = entry.get("reasoning") or {}
    expected_efforts = ["minimal", "low", "medium", "high", "xhigh", "max"]
    assert reasoning["efforts"] == expected_efforts
    assert reasoning["default"] == "max"
    assert reasoning["write"] == "parameters.reasoning.effort"

    # Standard only: no Contributor variant or duplicate cash model
    assert mc.get_model_config("muse-ember-1.0-contributor-oauth") is None
    assert mc.get_model_config("muse-ember-1.0") is None

    # Existing Muse models remain intact
    for existing_muse in (
        "muse-spark-1.3-oauth",
        "muse-spark-1.3-contributor-oauth",
        "muse-wonder-full-1.0-oauth",
        "muse-wonder-full-1.0-contributor-oauth",
    ):
        assert mc.get_model_config(existing_muse) is not None

    # Listed models & metadata surfaced to frontend catalog/tuning
    listed = dict(mc.listed_models())
    assert "muse-ember-1.0-oauth" in listed
    assert "muse-ember-1.0-contributor-oauth" not in listed

    all_metadata = mc.get_model_metadata()
    assert "muse-ember-1.0-oauth" in all_metadata
    metadata = all_metadata["muse-ember-1.0-oauth"]
    assert metadata["display_name"] == "Muse Ember 1.0"
    assert metadata["provider"] == "muse-oauth"
    assert metadata["access_type"] == "oauth"
    assert metadata["model_id"] == "muse-ember-1.0"
    assert metadata["context"] == 1048576
    assert metadata["input_modalities"] == ["text", "image"]
    assert metadata["reasoning_efforts"] == expected_efforts
    assert metadata["reasoning_effort_default"] == "max"
    assert metadata["prompt_guidance"] == "lean"
    assert "speed" not in metadata
    assert "intelligence" not in metadata

    # Dalton meta & nominal price card
    dalton_meta = load_dalton_meta()
    ember_meta = dalton_meta["muse-ember-1.0-oauth"]
    assert ember_meta["family"] == "meta-muse"
    assert ember_meta["billing"] == "subscription"
    assert ember_meta["tool_calling"] is True
    assert "notional_ref" not in ember_meta
    assert not ember_meta.get("forbidden_for_roles")

    np = ember_meta["notional_pricing"]
    assert np["input_pricing_mode"] == "input_dependent"
    assert np["output_pricing_mode"] == "input_dependent"
    assert "cached_input" not in np
    assert np["input_tiers"] == [
        {"max_tokens": 200000, "rate": 0.1, "cached_input": 0.004},
        {"max_tokens": None, "rate": 0.3, "cached_input": 0.012},
    ]
    assert np["output_tiers"] == [
        {"max_tokens": 200000, "rate": 0.5},
        {"max_tokens": None, "rate": 1.5},
    ]
    assert np["source"] == "https://dev.meta.ai/docs/pricing-rate-limits"
    assert np["verified_at"] == "2026-11-10"

    # Role policy helpers & check_roles validation
    assert family_of("muse-ember-1.0-oauth") == "meta-muse"
    assert is_forbidden_for_roles("muse-ember-1.0-oauth") is False
    assert is_text_only("muse-ember-1.0-oauth") is False

    warnings = check_roles(
        {"llm": {"name": "muse-ember-1.0-oauth"}},
        assist_model="glm-5.3-flash-plan",
        assist_fallback_models=["glm-5.3-plan"],
        reviewer_models=["claude-opus-5-5-oauth"],
        available_models={
            "muse-ember-1.0-oauth",
            "glm-5.3-flash-plan",
            "glm-5.3-plan",
            "claude-opus-5-5-oauth",
        },
    )
    warning_codes = {w["code"] for w in warnings}
    assert "role_forbidden_model" not in warning_codes
    assert "lead_text_only" not in warning_codes
    assert "reviewer_same_family" not in warning_codes

    # Default role configuration remains unchanged
    default_cfg = _load_default_agent_config()
    default_llm = default_cfg.get("llm") or {}
    assert default_llm.get("name") != "muse-ember-1.0-oauth"


@pytest.mark.asyncio
async def test_muse_ember_client_wire_payload_contributor_zero_and_tool_calling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify ChatMuseOpenAI built for muse-ember-1.0-oauth sends model='muse-ember-1.0',
    max_output_tokens=524288, reasoning effort, x-tbh-contributor-mode='0', and tools over the wire."""
    import httpx
    from langchain_core.tools import tool
    from src.dalton.llm.providers.muse.client import ChatMuseOpenAI

    monkeypatch.setattr(LLM, "_model_config", None)

    captured_requests: list[httpx.Request] = []
    sse_text_body = (
        'event: response.output_text.delta\n'
        'data: {"type":"response.output_text.delta","delta":"OK"}\n\n'
        'event: response.completed\n'
        'data: {"type":"response.completed","response":{"id":"resp_ember_1","object":"response","status":"completed",'
        '"output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"OK"}]}],'
        '"usage":{"input_tokens":12,"output_tokens":4,"total_tokens":16}}}\n\n'
    )
    sse_tool_body = (
        'event: response.output_item.added\n'
        'data: {"type":"response.output_item.added","output_index":0,"item":{"id":"fc_1","type":"function_call","status":"in_progress","call_id":"call_add_1","name":"add_numbers","arguments":""}}\n\n'
        'event: response.function_call_arguments.delta\n'
        'data: {"type":"response.function_call_arguments.delta","item_id":"fc_1","output_index":0,"delta":"{\\"a\\":2,\\"b\\":3}"}\n\n'
        'event: response.output_item.done\n'
        'data: {"type":"response.output_item.done","output_index":0,"item":{"id":"fc_1","type":"function_call","status":"completed","call_id":"call_add_1","name":"add_numbers","arguments":"{\\"a\\":2,\\"b\\":3}"}}\n\n'
        'event: response.completed\n'
        'data: {"type":"response.completed","response":{"id":"resp_ember_2","object":"response","status":"completed",'
        '"output":[{"type":"function_call","id":"fc_1","call_id":"call_add_1","name":"add_numbers","arguments":"{\\"a\\":2,\\"b\\":3}"}],'
        '"usage":{"input_tokens":20,"output_tokens":8,"total_tokens":28}}}\n\n'
    )

    async def _mock_handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        req_body = json.loads(request.content.decode("utf-8"))
        body_bytes = (
            sse_tool_body.encode("utf-8")
            if req_body.get("tools")
            else sse_text_body.encode("utf-8")
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=body_bytes,
        )

    transport = httpx.MockTransport(_mock_handler)
    async with httpx.AsyncClient(transport=transport) as async_http_client:
        llm_default = LLM(
            "muse-ember-1.0-oauth",
            api_key="fake-muse-token",
            http_async_client=async_http_client,
        )
        client = llm_default.get_llm()
        assert isinstance(client, ChatMuseOpenAI)
        assert client.model == "muse-ember-1.0"
        assert client.max_tokens == 524288
        assert client.profile["max_input_tokens"] == 1048576
        assert client.profile["max_output_tokens"] == 524288
        assert (client.default_headers or {})["x-tbh-contributor-mode"] == "0"

        # 1. Default invocation over MockTransport verifies merged wire headers and body
        resp_1 = await client.ainvoke([HumanMessage(content="hello")])
        assert resp_1.usage_metadata["input_tokens"] == 12
        assert resp_1.usage_metadata["output_tokens"] == 4
        assert len(captured_requests) == 1
        req_1 = captured_requests[0]
        assert req_1.headers["x-tbh-contributor-mode"] == "0"
        assert "x-tbh-session-id" in req_1.headers
        assert req_1.headers["x-tbh-session-id"] == req_1.headers["x-meta-ai-gateway-session-id"]
        body_1 = json.loads(req_1.content.decode("utf-8"))
        assert body_1["model"] == "muse-ember-1.0"
        assert body_1["max_output_tokens"] == 524288
        assert body_1["store"] is False
        assert "reasoning.encrypted_content" in body_1["include"]
        assert body_1["reasoning"] == {"summary": "auto", "effort": "max"}

        # 2. Explicit reasoning effort overrides (all 6 supported levels)
        for effort in ("minimal", "low", "medium", "high", "xhigh", "max"):
            client_eff = LLM(
                "muse-ember-1.0-oauth",
                api_key="fake-muse-token",
                reasoning_effort=effort,
                http_async_client=async_http_client,
            ).get_llm()
            eff_payload = client_eff._get_request_payload([HumanMessage(content="hi")])
            assert eff_payload["reasoning"] == {"summary": "auto", "effort": effort}

        # 3. Tool binding invoked over MockTransport verifies tools & tool_choice="auto" on wire
        @tool
        def add_numbers(a: int, b: int) -> int:
            """Add two integers."""
            return a + b

        bound_client = client.bind_tools([add_numbers], tool_choice="auto")
        resp_tool = await bound_client.ainvoke([HumanMessage(content="add 2 and 3")])
        assert len(captured_requests) == 2
        req_2 = captured_requests[1]
        assert req_2.headers["x-tbh-contributor-mode"] == "0"
        body_2 = json.loads(req_2.content.decode("utf-8"))
        assert body_2["model"] == "muse-ember-1.0"
        assert body_2["max_output_tokens"] == 524288
        assert body_2["reasoning"] == {"summary": "auto", "effort": "max"}
        assert body_2.get("tool_choice") == "auto"
        assert isinstance(body_2.get("tools"), list) and len(body_2["tools"]) == 1
        assert body_2["tools"][0]["name"] == "add_numbers"
        assert resp_tool.tool_calls and resp_tool.tool_calls[0]["name"] == "add_numbers"
        assert resp_tool.tool_calls[0]["args"] == {"a": 2, "b": 3}


# Compiled catalog normalizes Antigravity Carbon variants to "<Series> · <Effort>".
_CARBON_BY_EFFORT = {
    "low": "Gemini 4 Carbon · Low",
    "medium": "Gemini 4 Carbon · Medium",
    "high": "Gemini 4 Carbon · High",
}
# 2M prompt with 1M cached, plus 1M output: fresh input $2, cache $0.10, output $10.
_CARBON_USAGE = {
    "input_tokens": 2_000_000,
    "output_tokens": 1_000_000,
    "cached_tokens": 1_000_000,
}


def test_gemini_4_carbon_client_request_and_upstream_notional_price(monkeypatch):
    """Carbon is three Antigravity identities. The factory writes each effort
    onto thinkingLevel, and nominal cost follows the upstream card."""
    from src.dalton.llm.notional_pricing import resolve_notional_card
    from src.dalton.llm.role_policy import family_of, is_text_only
    from src.utils.tracking.core import calculate_cost_from_per_call_records

    monkeypatch.setattr(LLM, "_model_config", None)
    mc = LLM.get_model_config()
    meta = load_dalton_meta()
    listed = dict(mc.listed_models())
    catalog = mc.get_model_metadata()

    neon = LLM("gemini-4-neon-high-oauth", api_key="fake-ag-token")
    neon_client = neon.get_llm()
    assert isinstance(neon_client, ChatAntigravity)
    assert neon_client.model == "gemini-4-neon-high"
    assert neon_client.max_output_tokens == 262144
    assert neon_client.thinking_level == "high"
    assert meta["gemini-4-neon-high-oauth"]["notional_pricing"]["input"] == 3.0
    assert meta["gemini-4-neon-high-oauth"]["notional_pricing"]["output"] == 15.0
    neon_cash = find_model_pricing("gemini-4-neon", provider="gemini")
    assert neon_cash is not None
    neon_billed = calculate_cost_from_per_call_records(
        [
            {
                "model_name": "gemini-4-neon-high-oauth",
                "pricing_model_id": neon_client.metadata["pricing_model_id"],
                "pricing_provider": neon_client.metadata["pricing_provider"],
                "billing_type": neon_client.metadata["billing_type"],
                "usage": dict(_CARBON_USAGE),
            }
        ]
    )
    assert neon_billed["total_cost"] == 0.0
    assert neon_billed["platform_cost"] == 0.0
    expected_neon = (
        1_000_000 / 1_000_000 * float(neon_cash["input"])
        + 1_000_000 / 1_000_000 * float(neon_cash["output"])
        + 1_000_000 / 1_000_000 * float(neon_cash["cached_input"])
    )
    assert neon_billed["notional_cost"] == pytest.approx(expected_neon)
    neon_payload = neon_client._build_payload([HumanMessage(content="ping")])

    for effort, display_name in _CARBON_BY_EFFORT.items():
        key = f"gemini-4-carbon-{effort}-oauth"
        model_id = f"gemini-4-carbon-{effort}"
        assert key in listed
        entry = mc.get_model_config(key)
        assert entry["provider"] == "antigravity-oauth"
        assert entry["model_id"] == model_id
        assert entry["context"] == 1_048_576
        assert entry["parameters"]["max_output_tokens"] == 262144
        assert entry["reasoning"]["efforts"] == [effort]
        assert entry["reasoning"]["default"] == effort
        assert entry["reasoning"]["write"] == "parameters.thinking_level"

        assert mc.get_input_modalities(key) == ["text", "image", "pdf", "video"]
        assert mc.get_prompt_guidance(key) == "lean"
        assert mc.get_reasoning_efforts(key) == [effort]
        assert mc.get_reasoning_effort_default(key) == effort
        surfaced = catalog[key]
        assert surfaced.get("display_name") == display_name
        assert surfaced["context"] == 1_048_576
        assert surfaced["intelligence"] == 5
        assert surfaced["speed"] == 3
        assert family_of(key) == "google-gemini"
        assert is_text_only(key) is False

        carbon_meta = meta[key]
        assert carbon_meta["billing"] == "subscription"
        assert carbon_meta["tool_calling"] is True
        # DALTON: nominal cost follows the upstream card (providers.json), so
        # the introductory-to-list repricing arrives with the upstream sync.
        assert carbon_meta["notional_ref"] == "gemini-4-carbon"
        assert "notional_pricing" not in carbon_meta
        carbon_cash = find_model_pricing("gemini-4-carbon", provider="gemini")
        assert carbon_cash is not None
        card = resolve_notional_card(key)
        assert card["input"] == float(carbon_cash["input"])
        assert card["output"] == float(carbon_cash["output"])
        assert card["cached_input"] == float(carbon_cash["cached_input"])

        factory = LLM(key, api_key="fake-ag-token")
        assert factory.model == model_id
        assert factory.provider == "antigravity-oauth"
        assert factory.resolved_reasoning_effort == effort
        assert factory.parameters["thinking_level"] == effort
        assert factory.parameters["max_output_tokens"] == 262144
        assert factory.parameters["include_thoughts"] is True

        client = factory.get_llm()
        assert isinstance(client, ChatAntigravity)
        assert client.model == model_id
        assert client.max_output_tokens == 262144
        assert client.include_thoughts is True
        assert client.thinking_level == effort
        assert client.metadata["billing_type"] == "oauth"
        assert client.metadata["pricing_model_id"] == model_id
        assert client.metadata["pricing_provider"] == "antigravity-oauth"
        assert client.profile["max_input_tokens"] == 1_048_576
        assert client.profile["text_inputs"] is True
        assert client.profile["image_inputs"] is True
        assert client.profile["video_inputs"] is True
        assert client.profile["audio_inputs"] is False

        payload = client._build_payload([HumanMessage(content="ping")])
        assert payload["model"] == model_id
        assert set(payload) == set(neon_payload)
        assert set(payload["request"]) == set(neon_payload["request"])
        generation = payload["request"]["generationConfig"]
        assert set(generation) == set(neon_payload["request"]["generationConfig"])
        assert generation["maxOutputTokens"] == 262144
        assert generation["thinkingConfig"] == {
            "includeThoughts": True,
            "thinkingLevel": effort.upper(),
        }

        billed = calculate_cost_from_per_call_records(
            [
                {
                    "model_name": key,
                    "pricing_model_id": client.metadata["pricing_model_id"],
                    "pricing_provider": client.metadata["pricing_provider"],
                    "billing_type": client.metadata["billing_type"],
                    "usage": dict(_CARBON_USAGE),
                }
            ]
        )
        assert billed["total_cost"] == 0.0
        assert billed["platform_cost"] == 0.0
        assert billed["notional_cost"] == pytest.approx(
            float(carbon_cash["input"])
            + float(carbon_cash["output"])
            + float(carbon_cash["cached_input"])
        )

    clamped = LLM(
        "gemini-4-carbon-low-oauth",
        api_key="fake-ag-token",
        reasoning_effort="high",
    )
    assert clamped.resolved_reasoning_effort == "low"
    assert clamped.get_llm().thinking_level == "low"

    high = LLM("gemini-4-carbon-high-oauth", api_key="fake-ag-token").get_llm()
    bound = high.bind_tools(
        [
            {
                "type": "function",
                "function": {
                    "name": "ping_tool",
                    "description": "Echo text.",
                    "parameters": {
                        "type": "object",
                        "properties": {"text": {"type": "string"}},
                        "required": ["text"],
                    },
                },
            }
        ]
    )
    tool_payload = bound._build_payload([HumanMessage(content="ping")])
    declarations = tool_payload["request"]["tools"][0]["functionDeclarations"]
    assert declarations[0]["name"] == "ping_tool"
    assert tool_payload["model"] == "gemini-4-carbon-high"
    assert tool_payload["request"]["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "HIGH"


# Gemini 4 Hydrogen: four Antigravity identities, including xhigh. Nominal card
# chosen 2026-11-12 ($0.75 / $3.75 / $0.0375 per million tokens), estimated.
_HYDROGEN_EFFORTS = ("low", "medium", "high", "xhigh")
_HYDROGEN_SOURCE = (
    "https://huggingnews.com/ai/"
    "googles-gemini-4-hydrogen-ai-model-appears-in-cloud-billing-catalogue-e905b78c"
)


def test_gemini_4_hydrogen_catalog_xhigh_request_and_estimated_notional_price(monkeypatch):
    """Hydrogen is listed like Argon (no display_name) and xhigh reaches the
    request as thinkingLevel XHIGH; the nominal card is an estimate."""
    from src.dalton.llm.notional_pricing import resolve_notional_card
    from src.dalton.llm.role_policy import family_of, is_text_only
    from src.utils.tracking.core import calculate_cost_from_per_call_records

    monkeypatch.setattr(LLM, "_model_config", None)
    mc = LLM.get_model_config()
    meta = load_dalton_meta()
    listed = dict(mc.listed_models())
    catalog = mc.get_model_metadata()

    for effort in _HYDROGEN_EFFORTS:
        key = f"gemini-4-hydrogen-{effort}-oauth"
        model_id = f"gemini-4-hydrogen-{effort}"
        assert key in listed
        entry = mc.get_model_config(key)
        assert entry["provider"] == "antigravity-oauth"
        assert entry["model_id"] == model_id
        assert entry["context"] == 1_048_576
        assert entry["parameters"]["max_output_tokens"] == 262144
        assert entry["reasoning"] == {
            "efforts": [effort],
            "default": effort,
            "write": "parameters.thinking_level",
        }
        assert mc.get_input_modalities(key) == ["text", "image", "pdf", "video"]
        surfaced = catalog[key]
        from src.dalton.llm.antigravity_series import format_effort_display_label

        assert surfaced.get("display_name") == (
            f"Gemini 4 Hydrogen · {format_effort_display_label(effort)}"
        )
        assert family_of(key) == "google-gemini"
        assert is_text_only(key) is False

        stored = meta[key]["notional_pricing"]
        assert meta[key]["billing"] == "subscription"
        assert meta[key]["tool_calling"] is True
        assert stored["estimated"] is True
        assert stored["source"] == _HYDROGEN_SOURCE
        assert resolve_notional_card(key) == {
            "input": 0.75,
            "output": 3.75,
            "cached_input": 0.0375,
        }

        client = LLM(key, api_key="fake-ag-token").get_llm()
        assert isinstance(client, ChatAntigravity)
        assert client.model == model_id
        assert client.thinking_level == effort
        payload = client._build_payload([HumanMessage(content="ping")])
        assert payload["model"] == model_id
        assert payload["request"]["generationConfig"]["thinkingConfig"] == {
            "includeThoughts": True,
            "thinkingLevel": effort.upper(),
        }

        billed = calculate_cost_from_per_call_records(
            [
                {
                    "model_name": key,
                    "pricing_model_id": client.metadata["pricing_model_id"],
                    "pricing_provider": client.metadata["pricing_provider"],
                    "billing_type": client.metadata["billing_type"],
                    "usage": {
                        "input_tokens": 2_000_000,
                        "output_tokens": 1_000_000,
                        "cached_tokens": 1_000_000,
                    },
                }
            ]
        )
        assert billed["total_cost"] == 0.0
        # 1M fresh input $0.75 + 1M cached $0.0375 + 1M output $3.75.
        assert billed["notional_cost"] == pytest.approx(4.5375)


def test_antigravity_xhigh_is_a_thinking_level_and_derives_from_the_model_id():
    from src.dalton.llm.providers.antigravity.client import (
        _derive_thinking_level,
        _normalize_thinking_level,
    )

    assert _normalize_thinking_level("xhigh") == "XHIGH"
    assert _derive_thinking_level("gemini-4-hydrogen-xhigh") == "XHIGH"
    assert _derive_thinking_level("gemini-4-neon-high") == "HIGH"
    assert _normalize_thinking_level("max") is None


_NEON_EFFORTS = ("low", "medium", "high", "xhigh")
_NEON_SOURCE = "https://ai.google.dev/gemini-api/docs/pricing"


def test_gemini_4_neon_overlay_generally_available_and_notional_pricing(monkeypatch):
    """Neon (GA 2026-11-18) is configured like Hydrogen with four thinking levels and
    the published list price ($3/$15/$0.15) as its notional rate."""
    from unittest.mock import create_autospec

    from src.dalton.llm import overlay as overlay_mod
    from src.dalton.llm.notional_pricing import (
        build_notional_price_index,
        resolve_notional_card,
    )
    from src.dalton.llm.role_policy import family_of, is_text_only
    from src.utils.tracking.core import calculate_cost_from_per_call_records

    monkeypatch.setattr(LLM, "_model_config", None)
    mc = LLM.get_model_config()
    meta = load_dalton_meta()
    listed = dict(mc.listed_models())

    for effort in _NEON_EFFORTS:
        key = f"gemini-4-neon-{effort}-oauth"
        model_id = f"gemini-4-neon-{effort}"
        assert key in listed
        entry = mc.get_model_config(key)
        assert entry is not None
        assert entry["provider"] == "antigravity-oauth"
        assert entry["model_id"] == model_id
        assert entry["visible"] is True
        assert entry["prompt_guidance"] == "lean"
        assert entry["context"] == 1_048_576
        assert entry["parameters"] == {"include_thoughts": True, "max_output_tokens": 262144}
        assert entry["reasoning"] == {
            "efforts": [effort],
            "default": effort,
            "write": "parameters.thinking_level",
        }
        assert mc.get_input_modalities(key) == ["text", "image", "pdf", "video"]
        assert family_of(key) == "google-gemini"
        assert is_text_only(key) is False

        neon_meta = meta[key]
        assert neon_meta["billing"] == "subscription"
        assert neon_meta["tool_calling"] is True
        assert "awaiting_release" not in neon_meta
        stored = neon_meta["notional_pricing"]
        assert stored["estimated"] is False
        assert stored["source"] == _NEON_SOURCE
        assert stored["verified_at"] == "2026-11-19"
        assert resolve_notional_card(key) == {
            "input": 3.0,
            "output": 15.0,
            "cached_input": 0.15,
        }

        client = LLM(key, api_key="fake-ag-token").get_llm()
        assert isinstance(client, ChatAntigravity)
        assert client.model == model_id
        assert client.thinking_level == effort

        billed = calculate_cost_from_per_call_records(
            [
                {
                    "model_name": key,
                    "pricing_model_id": client.metadata["pricing_model_id"],
                    "pricing_provider": client.metadata["pricing_provider"],
                    "billing_type": client.metadata["billing_type"],
                    "usage": {
                        "input_tokens": 2_000_000,
                        "output_tokens": 1_000_000,
                        "cached_tokens": 1_000_000,
                    },
                }
            ]
        )
        assert billed["total_cost"] == 0.0
        assert billed["platform_cost"] == 0.0
        # 1M fresh input $3.0 + 1M cached $0.15 + 1M output $15.0 = $18.15.
        assert billed["notional_cost"] == pytest.approx(18.15)

    # Fallback table also provides the same rates when dalton_meta is unavailable.
    monkeypatch.setattr(
        overlay_mod,
        "load_dalton_meta",
        create_autospec(overlay_mod.load_dalton_meta, return_value={}),
    )
    fallback_idx = build_notional_price_index()
    for effort in _NEON_EFFORTS:
        assert fallback_idx[f"gemini-4-neon-{effort}-oauth"] == {
            "input": 3.0,
            "output": 15.0,
            "cached_input": 0.15,
        }


@pytest.mark.asyncio
async def test_removed_models_absent_and_visible_subscriptions_have_notional_prices(monkeypatch):
    """The Gemini 3.8 Flash / Grok 4.3 / Claude Fable 5.1 keys Dalton defined are
    absent from the merged catalog, available-models, and preference validation
    and, after sync 6, the upstream API entries are gone too;
    every visible subscription model resolves a notional price except the one
    documented upstream pricing gap."""
    # The operator kill switch must not decide what this test sees.
    monkeypatch.setenv("DALTON_DISABLED_PROVIDERS", "")

    from unittest.mock import create_autospec

    from src.dalton.llm.model_prefs import validate_dalton_model_preferences
    from src.dalton.llm.notional_pricing import (
        build_notional_price_index,
        is_subscription_model,
    )
    from src.dalton.services.provider_status import get_available_models_report
    from src.llms.preferences import TuningError
    from src.server.database import api_keys as api_keys_db
    from src.server.database import oauth_tokens as oauth_tokens_db

    removed_overlay_keys = {
        "gemini-3.8-flash-low-oauth",
        "gemini-3.8-flash-medium-oauth",
        "gemini-3.8-flash-high-oauth",
        "gemini-3-flash-oauth",
        "gemini-3.8-flash",
        "grok-4.3-oauth",
        "claude-fable-5-1-oauth",
        "claude-fable-5-1",
    }

    native = load_overlay_data(NATIVE_OVERLAY_PATH) or {}
    native_models = native.get("models") or {}
    native_overrides = native.get("model_overrides") or {}
    meta = load_dalton_meta()

    for key in removed_overlay_keys:
        assert key not in native_models, f"{key} still in native_overlay.json models"
        assert key not in native_overrides, f"{key} still in native_overlay.json model_overrides"
        assert key not in meta, f"{key} still in load_dalton_meta()"

    monkeypatch.setattr(LLM, "_model_config", None)
    mc = LLM.get_model_config()
    # The API-key entries gemini-3.8-flash and grok-4.3 belong to the upstream
    # manifest, which retires them itself in the next sync (sync 6 batches 3
    # and 4); retiring them here would break upstream's own manifest checks.
    removed_merged_prefixes = ("gemini-3.8-flash-", "claude-fable-5-1")
    for key in mc.llm_config:
        assert not key.startswith(removed_merged_prefixes), f"{key} still in merged catalog"
        assert key not in ("gemini-3-flash-oauth", "grok-4.3-oauth")

    removed_keys = (
        "gemini-3.8-flash-low-oauth",
        "gemini-3.8-flash-medium-oauth",
        "gemini-3.8-flash-high-oauth",
        "gemini-3-flash-oauth",
        "grok-4.3-oauth",
        "claude-fable-5-1",
        "claude-fable-5-1-oauth",
    )
    # Sync 6 retired the upstream API entries as well.
    for key in ("gemini-3.8-flash", "grok-4.3"):
        assert mc.get_model_config(key) is None, f"{key} still resolves in ModelConfig"
    for key in removed_keys:
        assert mc.get_model_config(key) is None, f"{key} still resolves in ModelConfig"
        with pytest.raises(TuningError, match="不在系统模型目录中"):
            validate_dalton_model_preferences({"dalton_assist_model": key})

    monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini-key")
    monkeypatch.setenv("XAI_API_KEY", "fake-xai-key")
    monkeypatch.setattr(
        oauth_tokens_db,
        "get_oauth_connection",
        create_autospec(
            oauth_tokens_db.get_oauth_connection,
            return_value={"status": "connected"},
        ),
    )
    monkeypatch.setattr(
        api_keys_db,
        "get_user_api_keys",
        create_autospec(
            api_keys_db.get_user_api_keys,
            return_value={
                "byok_enabled": True,
                "keys": {"gemini": "k-gem", "xai": "k-xai", "anthropic": "k-ant"},
                "base_urls": {},
            },
        ),
    )
    avail = await get_available_models_report(user_id="test-user")
    assert "gemini-4-neon" in avail["available_keys"]
    for key in removed_keys:
        assert key not in avail["available_keys"], f"{key} in available_keys"
        assert key not in avail["models"], f"{key} in available models report"
    for key in avail["models"]:
        assert not key.startswith(removed_merged_prefixes), f"{key} in available models report"
        assert key not in ("gemini-3-flash-oauth", "grok-4.3-oauth"), f"{key} in available models report"

    # All listed subscription models must have a notional pricing card.
    known_notional_gaps: set[str] = set()

    idx = build_notional_price_index()
    missing: set[str] = set()
    for key, entry in mc.listed_models():
        provider = str(entry.get("provider") or "")
        pinfo = mc.get_provider_info(provider)
        billing_type = "oauth" if pinfo.get("access_type") == "oauth" else ""
        if is_subscription_model(
            key,
            billing_type,
            pricing_model_id=entry.get("model_id"),
            pricing_provider=provider,
        ):
            if key not in idx:
                missing.add(key)

    assert missing == known_notional_gaps


def test_gemini_4_overlay_models_default_to_expansive_compaction_and_user_pref_overrides(monkeypatch):
    """Every gemini-4-* entry in the merged catalog (upstream API + overlay OAuth)
    defaults to `expansive` compaction, while account-level user tuning still overrides it."""
    from src.llms.preferences import compaction_profile_for, resolve_tuning

    monkeypatch.setattr(LLM, "_model_config", None)
    mc = LLM.get_model_config()
    gemini4_keys = [k for k in mc.llm_config if k.startswith("gemini-4-")]
    # No fixed count: an upstream sync that adds gemini-4-* API entries must
    # give them the same default (overlay model_overrides), and fails here if not.
    assert "gemini-4-neon" in gemini4_keys

    for key in gemini4_keys:
        entry = mc.get_model_config(key)
        assert entry is not None, key
        assert compaction_profile_for(entry) == "expansive", key
        assert mc.get_compaction_profile(key) == "expansive", key
        assert resolve_tuning({"compaction_profile": "moderate"}, key).compaction_profile == "moderate"


def test_antigravity_gemini_ratings_inherited_in_overlay_and_catalog(monkeypatch):
    """Antigravity Gemini entries carry intelligence, speed, and plain_language from their direct Gemini entries."""
    monkeypatch.setattr(LLM, "_model_config", None)
    mc = LLM.get_model_config()
    catalog = mc.get_model_metadata()
    overlay_models = (load_overlay_data(NATIVE_OVERLAY_PATH) or {}).get("models") or {}

    expected_by_prefix = {
        "gemini-4-neon-": (4, 4, 5),
        "gemini-4-carbon-": (5, 3, 5),
        "gemini-4-hydrogen-": (4, 5, None),
    }
    for prefix, (exp_int, exp_spd, exp_pln) in expected_by_prefix.items():
        matched = [
            k
            for k, v in overlay_models.items()
            if isinstance(v, dict)
            and v.get("provider") == "antigravity-oauth"
            and k.startswith(prefix)
        ]
        assert matched, f"Expected Antigravity entries for {prefix}"
        for key in matched:
            assert overlay_models[key]["intelligence"] == exp_int, key
            assert overlay_models[key]["speed"] == exp_spd, key
            assert catalog[key]["intelligence"] == exp_int, key
            assert catalog[key]["speed"] == exp_spd, key
            if exp_pln is not None:
                assert overlay_models[key]["plain_language"] == exp_pln, key
                assert catalog[key]["plain_language"] == exp_pln, key
            else:
                assert "plain_language" not in overlay_models[key], key
                assert "plain_language" not in catalog[key], key

    # Retired Antigravity models are absent from the static overlay
    for retired in (
        "gemini-4-argon-low-oauth",
        "gemini-4-argon-medium-oauth",
        "gemini-4-argon-high-oauth",
        "gpt-oss-120b-medium-oauth",
    ):
        assert retired not in overlay_models
        assert retired not in catalog


def test_inherit_antigravity_gemini_ratings_leaves_non_antigravity_unchanged():
    """Rating inheritance fills missing ratings (including plain_language) on antigravity-oauth Gemini entries only."""
    from src.dalton.llm.overlay import inherit_antigravity_gemini_ratings

    catalog: dict[str, Any] = {
        "gemini-4-neon": {
            "provider": "gemini",
            "model_id": "gemini-4-neon",
            "intelligence": 4,
            "speed": 4,
            "plain_language": 5,
        },
        "gemini-4-hydrogen": {"provider": "gemini", "model_id": "gemini-4-hydrogen", "intelligence": 5, "speed": 3},
        "gemini-4-neon-high-oauth": {"provider": "antigravity-oauth", "model_id": "gemini-4-neon-high"},
        "gemini-4-neon-explicit-oauth": {
            "provider": "antigravity-oauth",
            "model_id": "gemini-4-neon-low",
            "intelligence": 5,
            "plain_language": 2,
        },
        "gemini-4-hydrogen-high-oauth": {
            "provider": "antigravity-oauth",
            "model_id": "gemini-4-hydrogen-high",
            "intelligence": 5,
            "speed": 2,
        },
        # Non-Antigravity and non-Gemini entries must remain untouched
        "gemini-4-neon-custom": {"provider": "openrouter", "model_id": "gemini-4-neon-high"},
        "muse-ember-1.0-oauth": {"provider": "muse-oauth", "model_id": "muse-ember-1.0"},
        "gpt-6.2-astra-oauth": {"provider": "codex-oauth", "model_id": "gpt-6.2-astra"},
    }

    updated = inherit_antigravity_gemini_ratings(catalog)
    assert updated == 2
    assert catalog["gemini-4-neon-high-oauth"]["intelligence"] == 4
    assert catalog["gemini-4-neon-high-oauth"]["speed"] == 4
    assert catalog["gemini-4-neon-high-oauth"]["plain_language"] == 5
    # Explicit values take precedence over inherited values; only missing speed is filled
    assert catalog["gemini-4-neon-explicit-oauth"]["intelligence"] == 5
    assert catalog["gemini-4-neon-explicit-oauth"]["speed"] == 4
    assert catalog["gemini-4-neon-explicit-oauth"]["plain_language"] == 2
    # Explicit speed=2 on hydrogen-high is NOT overwritten by direct speed=3; no plain_language on hydrogen
    assert catalog["gemini-4-hydrogen-high-oauth"]["intelligence"] == 5
    assert catalog["gemini-4-hydrogen-high-oauth"]["speed"] == 2
    assert "plain_language" not in catalog["gemini-4-hydrogen-high-oauth"]
    # Non-Antigravity entries remain untouched
    for key in ("gemini-4-neon-custom", "muse-ember-1.0-oauth", "gpt-6.2-astra-oauth"):
        assert "intelligence" not in catalog[key]
        assert "speed" not in catalog[key]
        assert "plain_language" not in catalog[key]


def test_five_onboarding_series_ratings_and_metadata_plain_language(monkeypatch):
    """Static overlay (native_overlay.json only, without runtime sync file) carries exact calibrated
    intelligence/speed/plain_language ratings for all 19 entries across the 5 onboarding series,
    and get_model_metadata() surfaces plain_language only for rated models."""
    from src.dalton.llm import overlay as overlay_mod

    monkeypatch.setattr(overlay_mod, "OVERLAY_SOURCES", [("native", NATIVE_OVERLAY_PATH)])
    monkeypatch.setattr(LLM, "_model_config", None)
    mc = LLM.get_model_config()
    metadata = mc.get_model_metadata()

    expected_ratings: dict[str, tuple[int, int, int]] = {
        # Gemini 4 Neon: intelligence=4, speed=4, plain_language=5
        "gemini-4-neon": (4, 4, 5),
        "gemini-4-neon-low-oauth": (4, 4, 5),
        "gemini-4-neon-medium-oauth": (4, 4, 5),
        "gemini-4-neon-high-oauth": (4, 4, 5),
        "gemini-4-neon-xhigh-oauth": (4, 4, 5),
        # Gemini 4 Carbon: intelligence=5, speed=3, plain_language=5
        "gemini-4-carbon": (5, 3, 5),
        "gemini-4-carbon-low-oauth": (5, 3, 5),
        "gemini-4-carbon-medium-oauth": (5, 3, 5),
        "gemini-4-carbon-high-oauth": (5, 3, 5),
        # Claude Opus 5.5: intelligence=5, speed unchanged (3; high-oauth=2), plain_language=4
        "claude-opus-5-5": (5, 3, 4),
        "claude-opus-5-5-oauth": (5, 3, 4),
        "claude-opus-5-5-code": (5, 3, 4),
        "claude-opus-5-5-low-oauth": (5, 3, 4),
        "claude-opus-5-5-medium-oauth": (5, 3, 4),
        "claude-opus-5-5-high-oauth": (5, 2, 4),
        # GPT-6.2 Astra: intelligence=5, speed=2, plain_language=3
        "gpt-6.2-astra": (5, 2, 3),
        "gpt-6.2-astra-oauth": (5, 2, 3),
        # GPT-6.2 Sol: intelligence=4, speed=3, plain_language=3
        "gpt-6.2-sol": (4, 3, 3),
        "gpt-6.2-sol-oauth": (4, 3, 3),
    }

    series_prefixes = (
        "gemini-4-neon",
        "gemini-4-carbon",
        "claude-opus-5-5",
        "gpt-6.2-astra",
        "gpt-6.2-sol",
    )
    discovered = {
        k
        for k, v in mc.llm_config.items()
        if isinstance(v, dict)
        and any(k.startswith(p) or str(v.get("model_id") or "").startswith(p) for p in series_prefixes)
    }
    assert discovered == set(expected_ratings), f"Series keys drifted: {discovered ^ set(expected_ratings)}"

    for key, (exp_int, exp_spd, exp_pln) in expected_ratings.items():
        entry = mc.get_model_config(key)
        assert entry is not None, key
        assert entry["intelligence"] == exp_int, key
        assert entry["speed"] == exp_spd, key
        assert entry["plain_language"] == exp_pln, key
        if key in metadata:
            assert metadata[key]["intelligence"] == exp_int, key
            assert metadata[key]["speed"] == exp_spd, key
            assert metadata[key]["plain_language"] == exp_pln, key

    # All 5 Dalton setup candidates are listed and surface plain_language via get_model_metadata().
    for candidate in (
        "gemini-4-neon-high-oauth",
        "gemini-4-carbon-medium-oauth",
        "claude-opus-5-5-oauth",
        "claude-opus-5-5-medium-oauth",
        "gpt-6.2-astra-oauth",
        "gpt-6.2-sol-oauth",
    ):
        assert candidate in metadata, candidate
        assert metadata[candidate]["plain_language"] == expected_ratings[candidate][2], candidate

    # Non-five-series models must not carry plain_language.
    for other in ("gemini-4-hydrogen-low-oauth", "claude-sonnet-5-5-oauth", "grok-4.7-oauth"):
        entry = mc.get_model_config(other)
        assert entry is not None, other
        assert "plain_language" not in entry, other
        if other in metadata:
            assert "plain_language" not in metadata[other], other


def test_runtime_sync_antigravity_gemini_inherits_static_overlay_ratings(tmp_path, monkeypatch):
    """A runtime-synced Antigravity Gemini variant inherits calibrated intelligence/speed/plain_language
    from the static overlay's direct Gemini entry while keeping explicit ratings intact."""
    from src.dalton.llm import overlay as overlay_mod

    runtime_sync_path = tmp_path / "native_sync_overlay.json"
    runtime_sync_path.write_text(
        json.dumps(
            {
                "schema": "dalton-native-sync-overlay/1",
                "models": {
                    "gemini-4-neon-minimal-oauth": {
                        "model_id": "gemini-4-neon-minimal",
                        "provider": "antigravity-oauth",
                        "visible": True,
                    },
                    "gemini-4-carbon-xhigh-oauth": {
                        "model_id": "gemini-4-carbon-xhigh",
                        "provider": "antigravity-oauth",
                        "visible": True,
                        "speed": 2,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        overlay_mod,
        "OVERLAY_SOURCES",
        [("native", NATIVE_OVERLAY_PATH), ("native_sync", runtime_sync_path)],
    )
    monkeypatch.setattr(LLM, "_model_config", None)
    mc = LLM.get_model_config()

    neon_min = mc.get_model_config("gemini-4-neon-minimal-oauth")
    assert neon_min is not None
    assert neon_min["intelligence"] == 4
    assert neon_min["speed"] == 4
    assert neon_min["plain_language"] == 5

    carbon_xhigh = mc.get_model_config("gemini-4-carbon-xhigh-oauth")
    assert carbon_xhigh is not None
    assert carbon_xhigh["intelligence"] == 5
    # Explicit speed=2 wins over inherited direct speed=3; missing plain_language is inherited.
    assert carbon_xhigh["speed"] == 2
    assert carbon_xhigh["plain_language"] == 5


def test_agent_config_dalton_merged_fallback_order(monkeypatch):
    """Merged agent_config.yaml + agent_config.dalton.yaml defines the exact 6-model default fallback chain."""
    from harness.config.file_utils import load_yaml_config

    monkeypatch.setenv("APP_ENV", "dalton")
    merged = load_yaml_config(str(REPO_ROOT / "agent_config.yaml"), use_cache=False)
    assert (merged.get("llm") or {}).get("fallback") == [
        "gemini-4-neon-high-oauth",
        "claude-opus-5-5-oauth",
        "gpt-6.2-sol-oauth",
        "grok-4.7-oauth",
        "muse-wonder-1.0-oauth",
        "deepseek-flash",
    ]


def test_glm_5_4_plan_and_payg_overlay_resolution_pricing_and_clients(monkeypatch):
    """Verify glm-5.4-plan (Coding Plan via z-ai-cn-coding) and glm-5.4 (pay-as-you-go via z-ai)
    both resolve from native_overlay.json with expected modalities, pricing, notional rates,
    clients, and availability in Standalone Core without changing 5.3 defaults."""
    from langchain_anthropic import ChatAnthropic
    from src.dalton.llm.notional_pricing import (
        build_notional_price_index,
        is_subscription_model,
    )
    from src.dalton.llm.overlay import _filter_generic_overlay
    from src.llms.llm import create_llm
    from src.llms.pricing_utils import resolve_pricing_identity
    from src.llms.vendor.langchain_zai import ChatZai

    monkeypatch.setattr(LLM, "_model_config", None)
    mc = LLM.get_model_config()
    dalton_meta = load_dalton_meta()

    # 1) Coding Plan subscription entry: glm-5.4-plan -> z-ai-cn-coding
    plan_cfg = mc.get_model_config("glm-5.4-plan")
    assert plan_cfg is not None
    assert plan_cfg["provider"] == "z-ai-cn-coding"
    assert plan_cfg["model_id"] == "glm-5.4"
    assert plan_cfg["visible"] is True
    assert plan_cfg["context"] == 1000000
    assert plan_cfg["parameters"]["max_tokens"] == 128000
    assert plan_cfg["parameters"]["thinking"] == {"type": "enabled"}
    # PDF is left out until the Coding Plan endpoint is verified to accept document blocks.
    assert plan_cfg["input_modalities"] == ["text", "image"]
    assert plan_cfg["intelligence"] >= mc.get_model_config("glm-5.3-plan")["intelligence"]
    assert plan_cfg["reasoning"] == {
        "efforts": ["low", "high", "max"],
        "default": "low",
        "write": "parameters.output_config.effort",
        "on": {"parameters.thinking.type": "enabled"},
    }

    assert resolve_pricing_identity("glm-5.4-plan", billing_type="platform") == (
        "z-ai-cn-coding",
        "glm-5.4",
    )
    plan_card_direct = find_model_pricing("glm-5.4-plan")
    plan_card_prov = find_model_pricing("glm-5.4", provider="z-ai-cn-coding")
    for card in (plan_card_direct, plan_card_prov):
        assert card is not None
        assert card["input"] == 0.0
        assert card["cached_input"] == 0.0
        assert card["output"] == 0.0

    assert dalton_meta["glm-5.4-plan"]["family"] == "zai-glm"
    assert dalton_meta["glm-5.4-plan"]["billing"] == "subscription"
    assert dalton_meta["glm-5.4-plan"]["notional_ref"] == "glm-5.4"
    assert dalton_meta["glm-5.4-plan"]["tool_calling"] is True
    assert is_subscription_model("glm-5.4-plan") is True

    # 2) Pay-as-you-go entry: glm-5.4 -> z-ai (estimated at 2/3 of glm-5.3)
    payg_cfg = mc.get_model_config("glm-5.4")
    assert payg_cfg is not None
    assert payg_cfg["provider"] == "z-ai"
    assert payg_cfg["model_id"] == "glm-5.4"
    assert payg_cfg["display_name"] == "GLM-5.4"
    # Hidden until Z.AI opens the pay-as-you-go API; the catalog entry and estimate stay.
    assert payg_cfg["visible"] is False
    assert payg_cfg["context"] == 1000000
    assert payg_cfg["parameters"]["max_tokens"] == 128000
    assert payg_cfg["extra_body"] == {
        "thinking": {"type": "enabled", "clear_thinking": False}
    }
    assert payg_cfg["input_modalities"] == ["text", "image"]
    assert payg_cfg["intelligence"] >= mc.get_model_config("glm-5.3")["intelligence"]
    assert payg_cfg["reasoning"] == {
        "efforts": ["low", "high", "max"],
        "default": "high",
        "write": "extra_body.reasoning_effort",
    }

    assert resolve_pricing_identity("glm-5.4", billing_type="platform") == ("z-ai", "glm-5.4")
    assert resolve_pricing_identity("glm-5.4", billing_type="byok") == ("z-ai", "glm-5.4")
    payg_card_direct = find_model_pricing("glm-5.4")
    payg_card_prov = find_model_pricing("glm-5.4", provider="z-ai")
    for card in (payg_card_direct, payg_card_prov):
        assert card is not None
        assert card["input"] == pytest.approx(0.9333)
        assert card["cached_input"] == pytest.approx(0.1733)
        assert card["output"] == pytest.approx(2.9333)

    zai_entries = [e for e in mc.manifest["models"]["z-ai"] if e.get("id") == "glm-5.4"]
    assert len(zai_entries) == 1
    assert "官方价格未公布，按 GLM-5.3 的 2/3 估算" in zai_entries[0]["description"]

    assert dalton_meta["glm-5.4"]["family"] == "zai-glm"
    assert dalton_meta["glm-5.4"]["billing"] == "cash"
    assert dalton_meta["glm-5.4"]["tool_calling"] is True
    assert is_subscription_model("glm-5.4") is False

    # Notional price index resolves glm-5.4-plan -> glm-5.4 estimated rates without marking glm-5.4 as subscription
    notional_idx = build_notional_price_index()
    assert notional_idx["glm-5.4-plan"] == {
        "input": 0.9333,
        "output": 2.9333,
        "cached_input": 0.1733,
    }
    assert "glm-5.4" not in notional_idx

    # 3) Model metadata and client instantiation
    metadata = mc.get_model_metadata()
    assert metadata["glm-5.4-plan"]["provider"] == "z-ai-cn-coding"
    assert metadata["glm-5.4-plan"]["access_type"] == "coding_plan"
    assert metadata["glm-5.4-plan"]["pricing"] == {"input": 0.0, "output": 0.0}
    # The pay-as-you-go entry is hidden until Z.AI opens its API, so it is not listed.
    assert "glm-5.4" not in metadata

    monkeypatch.setenv("ZAI_CN_CODING_API_KEY", "test-zai-coding-key")
    monkeypatch.setenv("ZAI_API_KEY", "test-zai-api-key")
    plan_client = create_llm("glm-5.4-plan")
    assert isinstance(plan_client, ChatAnthropic)
    assert plan_client.model == "glm-5.4"
    assert plan_client.anthropic_api_url == "https://open.bigmodel.cn/api/anthropic"

    payg_client = create_llm("glm-5.4")
    assert isinstance(payg_client, ChatZai)
    assert payg_client.model_name == "glm-5.4"
    assert payg_client.profile["max_input_tokens"] == 1000000
    assert payg_client.profile["max_output_tokens"] == 128000

    # 4) Both entries survive Core generic overlay filtering (shared Everflow/Core architecture)
    generic = _filter_generic_overlay(load_overlay_data(NATIVE_OVERLAY_PATH) or {})
    assert "glm-5.4-plan" in generic["models"]
    assert "glm-5.4" in generic["models"]
    assert any(e["id"] == "glm-5.4" for e in generic["providers"]["models"]["z-ai-cn-coding"])
    assert any(e["id"] == "glm-5.4" for e in generic["providers"]["models"]["z-ai"])


# ═══════════════════════════════════════════════════════════════════════════════
# Muse Transparent `Task` Tool Aliasing (Wire `DaltonTask` <-> Local `Task`)
# ═══════════════════════════════════════════════════════════════════════════════


def _muse_sse_for_function_calls(
    calls: list[tuple[str, str, str, str]],
    *,
    done_only: bool = False,
) -> bytes:
    """Build synthetic Responses API SSE for one or more `(fc_id, call_id, name, raw_args_json)` calls."""
    events = [
        (
            "event: response.created\n"
            'data: {"type":"response.created","sequence_number":0,"response":{"id":"resp_m1","object":"response","status":"in_progress","output":[]}}\n\n'
        )
    ]
    seq = 1
    out_items = []
    for idx, (fc_id, call_id, name, args_str) in enumerate(calls):
        events.append(
            "event: response.output_item.added\n"
            f"data: {json.dumps({'type': 'response.output_item.added', 'sequence_number': seq, 'output_index': idx, 'item': {'id': fc_id, 'type': 'function_call', 'status': 'in_progress', 'call_id': call_id, 'name': name, 'arguments': ''}})}\n\n"
        )
        seq += 1
        if not done_only:
            events.append(
                "event: response.function_call_arguments.delta\n"
                f"data: {json.dumps({'type': 'response.function_call_arguments.delta', 'sequence_number': seq, 'item_id': fc_id, 'output_index': idx, 'delta': args_str})}\n\n"
            )
            seq += 1
        out_items.append(
            {
                "id": fc_id,
                "type": "function_call",
                "status": "completed",
                "call_id": call_id,
                "name": name,
                "arguments": args_str,
            }
        )
    for idx, (fc_id, _call_id, _name, args_str) in enumerate(calls):
        events.append(
            "event: response.function_call_arguments.done\n"
            f"data: {json.dumps({'type': 'response.function_call_arguments.done', 'sequence_number': seq, 'item_id': fc_id, 'output_index': idx, 'arguments': args_str})}\n\n"
        )
        seq += 1
    events.append(
        "event: response.completed\n"
        f"data: {json.dumps({'type': 'response.completed', 'sequence_number': seq, 'response': {'id': 'resp_m1', 'object': 'response', 'status': 'completed', 'output': out_items, 'usage': {'input_tokens': 20, 'output_tokens': 10, 'total_tokens': 30}}})}\n\n"
    )
    return "".join(events).encode("utf-8")


def _muse_json_for_function_calls(calls: list[tuple[str, str, str, str]]) -> dict[str, Any]:
    return {
        "id": "resp_ns_m1",
        "object": "response",
        "created_at": 1735689600,
        "model": "muse-wonder-1.0",
        "status": "completed",
        "output": [
            {
                "id": fc_id,
                "type": "function_call",
                "status": "completed",
                "call_id": call_id,
                "name": name,
                "arguments": args_str,
            }
            for fc_id, call_id, name, args_str in calls
        ],
        "usage": {"input_tokens": 20, "output_tokens": 10, "total_tokens": 30},
    }


@pytest.mark.asyncio
async def test_muse_task_tool_alias_roundtrip_all_modes_and_callbacks():
    """Verify Muse aliases `Task` -> `DaltonTask` on wire and restores `Task` across sync/async stream/non-stream, callbacks, parallel calls, and invalid JSON tool calls."""
    import httpx
    from langchain_core.callbacks import AsyncCallbackHandler, BaseCallbackHandler
    from langchain_core.messages import SystemMessage
    from langchain_core.tools import tool

    @tool("Task")
    def task_tool(description: str, prompt: str, subagent_type: str = "research") -> str:
        """Launch a subagent for complex tasks."""
        return f"started:{subagent_type}:{description}"

    @tool("Bash")
    def bash_tool(command: str) -> str:
        """Run a shell command."""
        return f"ran:{command}"

    captured_wire: list[dict[str, Any]] = []

    def _build_response(request: httpx.Request, *, done_only: bool = False, broken_json: bool = False) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_wire.append(body)
        wire_names = [t.get("name") for t in (body.get("tools") or [])]
        assert "Task" not in wire_names, f"Muse wire payload must not contain raw Task: {wire_names}"
        task_args = "not-json-at-all" if broken_json else json.dumps(
            {"description": "Check SEC", "prompt": "read 10-K", "subagent_type": "research"}
        )
        calls = [
            ("fc_1", "call_1", "DaltonTask", task_args),
            ("fc_2", "call_2", "Bash", json.dumps({"command": "ls"})),
        ]
        if body.get("stream"):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_muse_sse_for_function_calls(calls, done_only=done_only),
            )
        return httpx.Response(
            200,
            headers={"content-type": "application/json"},
            json=_muse_json_for_function_calls(calls),
        )

    class _AsyncRecorder(AsyncCallbackHandler):
        def __init__(self) -> None:
            self.chunks: list[Any] = []

        async def on_llm_new_token(self, token: str, *, chunk: Any = None, **kwargs: Any) -> None:
            if chunk is not None:
                self.chunks.append(chunk)

    class _SyncRecorder(BaseCallbackHandler):
        def __init__(self) -> None:
            self.chunks: list[Any] = []

        def on_llm_new_token(self, token: str, *, chunk: Any = None, **kwargs: Any) -> None:
            if chunk is not None:
                self.chunks.append(chunk)

    msgs_block_sys = [
        SystemMessage(content=[{"type": "text", "text": "Coordinate via Task()."}, {"type": "text", "text": "Baseline."}]),
        HumanMessage(content="Use Task to inspect Task and DaltonTask."),
    ]

    # 1. Async stream (.delta + .done) + callbacks + list-block system prompt + tool_choice
    async def _async_delta(request: httpx.Request) -> httpx.Response:
        return _build_response(request, done_only=False)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_async_delta)) as hc:
        client = LLM("muse-wonder-1.0-oauth", api_key="fake", http_async_client=hc).get_llm(cache_key="t-alias-1")
        bound = client.bind_tools([task_tool, bash_tool], tool_choice={"type": "function", "name": "Task"})
        rec = _AsyncRecorder()
        chunks = [ch async for ch in bound.astream(msgs_block_sys, config={"callbacks": [rec]})]
        agg = chunks[0]
        for ch in chunks[1:]:
            agg = agg + ch

        assert [tc["name"] for tc in agg.tool_calls] == ["Task", "Bash"]
        assert [b["name"] for b in agg.content if isinstance(b, dict) and b.get("type") == "function_call"] == ["Task", "Bash"]
        assert [b["name"] for b in agg.content_blocks if b.get("type") == "tool_call"] == ["Task", "Bash"]
        assert [tcc["name"] for tcc in agg.tool_call_chunks] == ["Task", "Bash"]

        cb_content_names = [
            b.get("name")
            for ch in rec.chunks
            for b in (ch.message.content if isinstance(ch.message.content, list) else [])
            if isinstance(b, dict) and b.get("name")
        ]
        cb_tcc_names = [
            tcc.get("name")
            for ch in rec.chunks
            for tcc in (ch.message.tool_call_chunks or [])
            if tcc.get("name")
        ]
        assert cb_content_names == ["Task", "Bash"]
        assert cb_tcc_names == ["Task", "Bash"]

        wire = captured_wire[-1]
        assert [t["name"] for t in wire["tools"]] == ["DaltonTask", "Bash"]
        assert wire["tool_choice"] == {"type": "function", "name": "DaltonTask"}
        assert "DaltonTask" in wire["tools"][0]["description"]
        assert "DaltonTask" not in wire["tools"][1]["description"]
        # Additive developer note preserves original system blocks and leaves user text untouched
        dev_blocks = wire["input"][0]["content"]
        assert len(dev_blocks) == 3
        assert dev_blocks[0]["text"] == "Coordinate via Task()."
        assert dev_blocks[1]["text"] == "Baseline."
        assert "DaltonTask" in dev_blocks[2]["text"]
        assert wire["input"][1]["content"] == "Use Task to inspect Task and DaltonTask."
        # Caller-owned bind_tools kwargs remain unmutated
        assert bound.kwargs["tools"][0]["function"]["name"] == "Task"
        assert "DaltonTask" not in bound.kwargs["tools"][0]["function"]["description"]

        # 2. Async non-stream (streaming=False)
        client_ns = client.model_copy(update={"streaming": False})
        res_ns = await client_ns.bind_tools([task_tool, bash_tool]).ainvoke(msgs_block_sys)
        assert [tc["name"] for tc in res_ns.tool_calls] == ["Task", "Bash"]
        assert [b["name"] for b in res_ns.content if isinstance(b, dict) and b.get("type") == "function_call"] == ["Task", "Bash"]
        assert [b["name"] for b in res_ns.content_blocks if b.get("type") == "tool_call"] == ["Task", "Bash"]

    # 3. Async stream (.done-only parallel tool calls via _track_codex_call)
    async def _async_done_only(request: httpx.Request) -> httpx.Response:
        return _build_response(request, done_only=True)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_async_done_only)) as hc:
        client = LLM("muse-wonder-1.0-oauth", api_key="fake", http_async_client=hc).get_llm(cache_key="t-alias-2")
        res_done = await client.bind_tools([task_tool, bash_tool]).ainvoke(msgs_block_sys)
        assert [tc["name"] for tc in res_done.tool_calls] == ["Task", "Bash"]
        assert res_done.tool_calls[0]["args"]["subagent_type"] == "research"
        assert res_done.tool_calls[1]["args"]["command"] == "ls"

    # 4. Invalid JSON arguments restore `invalid_tool_calls` name to `Task` (stream & non-stream)
    async def _async_broken(request: httpx.Request) -> httpx.Response:
        return _build_response(request, done_only=False, broken_json=True)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_async_broken)) as hc:
        client = LLM("muse-wonder-1.0-oauth", api_key="fake", http_async_client=hc).get_llm(cache_key="t-alias-3")
        res_bad_stream = await client.bind_tools([task_tool, bash_tool]).ainvoke(msgs_block_sys)
        assert [itc["name"] for itc in res_bad_stream.invalid_tool_calls] == ["Task"]
        assert [tc["name"] for tc in res_bad_stream.tool_calls] == ["Bash"]

        res_bad_ns = await client.model_copy(update={"streaming": False}).bind_tools([task_tool, bash_tool]).ainvoke(msgs_block_sys)
        assert [itc["name"] for itc in res_bad_ns.invalid_tool_calls] == ["Task"]
        assert [tc["name"] for tc in res_bad_ns.tool_calls] == ["Bash"]

    # 5. Sync stream + sync non-stream + sync callback
    with httpx.Client(transport=httpx.MockTransport(lambda req: _build_response(req, done_only=False))) as sc:
        client_sync = LLM("muse-wonder-1.0-oauth", api_key="fake", http_client=sc).get_llm(cache_key="t-alias-4")
        rec_s = _SyncRecorder()
        s_chunks = list(client_sync.bind_tools([task_tool, bash_tool]).stream(msgs_block_sys, config={"callbacks": [rec_s]}))
        s_agg = s_chunks[0]
        for ch in s_chunks[1:]:
            s_agg = s_agg + ch
        assert [tc["name"] for tc in s_agg.tool_calls] == ["Task", "Bash"]
        assert [b["name"] for b in s_agg.content if isinstance(b, dict) and b.get("type") == "function_call"] == ["Task", "Bash"]
        assert [
            tcc.get("name")
            for ch in rec_s.chunks
            for tcc in (ch.message.tool_call_chunks or [])
            if tcc.get("name")
        ] == ["Task", "Bash"]

        s_ns = client_sync.model_copy(update={"streaming": False}).bind_tools([task_tool, bash_tool]).invoke(msgs_block_sys)
        assert [tc["name"] for tc in s_ns.tool_calls] == ["Task", "Bash"]
        assert [b["name"] for b in s_ns.content if isinstance(b, dict) and b.get("type") == "function_call"] == ["Task", "Bash"]


@pytest.mark.asyncio
async def test_muse_task_alias_collision_and_concurrent_isolation():
    """Verify native `DaltonTask` tool collision resolves safely to `DaltonTask_2` and concurrent calls on one client never leak alias state."""
    import asyncio

    import httpx
    from langchain_core.messages import SystemMessage
    from langchain_core.tools import tool

    @tool("Task")
    def task_tool(description: str, prompt: str) -> str:
        """Launch a subagent."""
        return description

    @tool("DaltonTask")
    def native_dalton_task(query: str) -> str:
        """Native tool already named DaltonTask."""
        return query

    @tool("Bash")
    def bash_tool(command: str) -> str:
        """Run shell."""
        return command

    wire_by_case: dict[str, dict[str, Any]] = {}

    async def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        case = body["input"][-1]["content"]
        wire_by_case[case] = body
        await asyncio.sleep(0.01)
        if case == "normal":
            calls = [("fc_a", "call_a", "DaltonTask", json.dumps({"description": "A", "prompt": "pA"}))]
        elif case == "collision":
            calls = [
                ("fc_b1", "call_b1", "DaltonTask_2", json.dumps({"description": "B", "prompt": "pB"})),
                ("fc_b2", "call_b2", "DaltonTask", json.dumps({"query": "native-q"})),
            ]
        elif case == "native_only":
            calls = [("fc_c", "call_c", "DaltonTask", json.dumps({"query": "only-native"}))]
        else:
            raise AssertionError(f"Unexpected case: {case}")
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_muse_sse_for_function_calls(calls),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as hc:
        shared = LLM("muse-wonder-1.0-oauth", api_key="fake", http_async_client=hc).get_llm(cache_key="t-conc")
        r_norm, r_coll, r_nat = await asyncio.gather(
            shared.bind_tools([task_tool, bash_tool]).ainvoke([SystemMessage(content="sys"), HumanMessage(content="normal")]),
            shared.bind_tools([task_tool, native_dalton_task, bash_tool]).ainvoke([SystemMessage(content="sys"), HumanMessage(content="collision")]),
            shared.bind_tools([native_dalton_task, bash_tool]).ainvoke([SystemMessage(content="sys"), HumanMessage(content="native_only")]),
        )

    assert [tc["name"] for tc in r_norm.tool_calls] == ["Task"]
    assert [tc["name"] for tc in r_coll.tool_calls] == ["Task", "DaltonTask"]
    assert r_coll.tool_calls[1]["args"] == {"query": "native-q"}
    assert [tc["name"] for tc in r_nat.tool_calls] == ["DaltonTask"]

    assert [t["name"] for t in wire_by_case["normal"]["tools"]] == ["DaltonTask", "Bash"]
    assert [t["name"] for t in wire_by_case["collision"]["tools"]] == ["DaltonTask_2", "DaltonTask", "Bash"]
    assert "DaltonTask_2" in wire_by_case["collision"]["tools"][0]["description"]
    assert "DaltonTask_2" not in wire_by_case["collision"]["tools"][1]["description"]
    assert [t["name"] for t in wire_by_case["native_only"]["tools"]] == ["DaltonTask", "Bash"]
    assert "Tool name note" not in wire_by_case["native_only"]["input"][0]["content"]


def test_muse_task_history_replay_and_other_providers_unchanged():
    """Verify historical `Task` function_calls replay cleanly on Muse (with or without `Task` tool bound) while ChatCodexOpenAI and ChatOpenAI stay untouched."""
    from langchain_core.messages import SystemMessage
    from langchain_core.tools import tool
    from langchain_openai import ChatOpenAI

    from src.llms.extension import ChatCodexOpenAI

    @tool("Task")
    def task_tool(description: str, prompt: str) -> str:
        """Launch a subagent."""
        return description

    @tool("DaltonTask")
    def native_dalton_task(query: str) -> str:
        """Native tool named DaltonTask."""
        return query

    @tool("Bash")
    def bash_tool(command: str) -> str:
        """Run shell."""
        return command

    hist = [
        SystemMessage(content="sys"),
        HumanMessage(content="run research"),
        AIMessage(
            content=[
                {
                    "type": "function_call",
                    "name": "Task",
                    "arguments": '{"description":"D","prompt":"P"}',
                    "call_id": "call_h1",
                    "id": "fc_h1",
                }
            ],
            tool_calls=[{"name": "Task", "args": {"description": "D", "prompt": "P"}, "id": "call_h1", "type": "tool_call"}],
        ),
        ToolMessage(content="started:D", tool_call_id="call_h1", name="Task"),
    ]

    muse = LLM("muse-wonder-1.0-oauth", api_key="fake").get_llm(cache_key="t-hist")
    # 1. Follow-up turn with Task bound
    p_muse = muse._get_request_payload(hist, **muse.bind_tools([task_tool, bash_tool]).kwargs)
    assert [t["name"] for t in p_muse["tools"]] == ["DaltonTask", "Bash"]
    assert [x["name"] for x in p_muse["input"] if x.get("type") == "function_call"] == ["DaltonTask"]

    # 2. Tail/no-subagent turn: Task omitted from tools, but history has Task -> rewrites history only, no prompt note
    p_tail = muse._get_request_payload(hist, **muse.bind_tools([bash_tool]).kwargs)
    assert [t["name"] for t in p_tail["tools"]] == ["Bash"]
    assert [x["name"] for x in p_tail["input"] if x.get("type") == "function_call"] == ["DaltonTask"]
    assert "Tool name note" not in p_tail["input"][0]["content"]

    # 3. Tail turn where native DaltonTask is bound -> history Task avoids collision via DaltonTask_2
    p_tail_coll = muse._get_request_payload(hist, **muse.bind_tools([native_dalton_task, bash_tool]).kwargs)
    assert [t["name"] for t in p_tail_coll["tools"]] == ["DaltonTask", "Bash"]
    assert [x["name"] for x in p_tail_coll["input"] if x.get("type") == "function_call"] == ["DaltonTask_2"]

    # 4. ChatCodexOpenAI and ChatOpenAI remain completely unchanged (model switching works cleanly)
    codex = ChatCodexOpenAI(model="gpt-6.2-sol", api_key="fake", output_version="responses/v1", store=False)
    p_codex = codex._get_request_payload(hist, **codex.bind_tools([task_tool, bash_tool]).kwargs)
    assert [t["name"] for t in p_codex["tools"]] == ["Task", "Bash"]
    assert [x["name"] for x in p_codex["input"] if x.get("type") == "function_call"] == ["Task"]
    assert "DaltonTask" not in json.dumps(p_codex)

    openai_client = ChatOpenAI(model="gpt-5", api_key="fake", output_version="responses/v1")
    p_openai = openai_client._get_request_payload(hist, **openai_client.bind_tools([task_tool, bash_tool]).kwargs)
    assert [t["name"] for t in p_openai["tools"]] == ["Task", "Bash"]
    assert [x["name"] for x in p_openai["input"] if x.get("type") == "function_call"] == ["Task"]
    assert "DaltonTask" not in json.dumps(p_openai)


@pytest.mark.asyncio
async def test_muse_task_alias_real_background_subagent_middleware_graph():
    """End-to-end offline check: BackgroundSubagentMiddleware + SubAgentMiddleware intercept restored `Task` cleanly while Muse wire only ever sees `DaltonTask`."""
    import asyncio

    import httpx
    from langchain.agents import create_agent
    from langchain_core.tools import tool
    from langgraph.checkpoint.memory import MemorySaver

    from harness.agent.middleware import (
        BackgroundSubagentMiddleware,
        SubAgentMiddleware,
    )
    from harness.agent.middleware.background_subagent.registry import (
        BackgroundTaskRegistry,
    )

    @tool("Bash")
    def bash_tool(command: str) -> str:
        """Run shell."""
        return f"ran:{command}"

    wire_requests: list[dict[str, Any]] = []
    call_count = 0

    sse_done = (
        b"event: response.created\n"
        b'data: {"type":"response.created","sequence_number":0,"response":{"id":"resp_d","object":"response","status":"in_progress","output":[]}}\n\n'
        b"event: response.output_text.delta\n"
        b'data: {"type":"response.output_text.delta","sequence_number":1,"item_id":"msg_d","output_index":0,"content_index":0,"delta":"Done."}\n\n'
        b"event: response.completed\n"
        b'data: {"type":"response.completed","sequence_number":2,"response":{"id":"resp_d","object":"response","status":"completed","output":[{"id":"msg_d","type":"message","role":"assistant","status":"completed","content":[{"type":"output_text","text":"Done.","annotations":[]}]}],"usage":{"input_tokens":15,"output_tokens":3,"total_tokens":18}}}\n\n'
    )

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        body = json.loads(request.content.decode("utf-8"))
        wire_requests.append(body)
        if call_count == 1:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_muse_sse_for_function_calls(
                    [
                        (
                            "fc_g1",
                            "call_g1",
                            "DaltonTask",
                            json.dumps(
                                {
                                    "description": "Check news",
                                    "prompt": "Find Q4 updates",
                                    "subagent_type": "research",
                                }
                            ),
                        )
                    ]
                ),
            )
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_done)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as hc:
        muse_client = LLM("muse-wonder-1.0-oauth", api_key="fake", http_async_client=hc).get_llm(cache_key="t-bg-graph")
        registry = BackgroundTaskRegistry()
        bg_mw = BackgroundSubagentMiddleware(
            timeout=30.0,
            subagent_types=frozenset({"research"}),
            enabled=True,
            registry=registry,
        )
        sub_mw = SubAgentMiddleware(
            default_model=muse_client,
            default_tools=[bash_tool],
            subagents=[
                {
                    "name": "research",
                    "description": "Research helper",
                    "system_prompt": "You are a researcher.",
                    "tools": [bash_tool],
                }
            ],
            general_purpose_agent=False,
            registry=registry,
        )
        graph = create_agent(
            muse_client,
            system_prompt="Delegate with Task().",
            tools=[bash_tool, *bg_mw.tools],
            middleware=[sub_mw, bg_mw],
            checkpointer=MemorySaver(),
        )
        final_state = await graph.ainvoke(
            {"messages": [HumanMessage(content="Research Q4")]},
            config={"configurable": {"thread_id": "t-bg-graph"}},
        )
        await asyncio.sleep(0.05)

    ai_msgs = [m for m in final_state["messages"] if isinstance(m, AIMessage)]
    tool_msgs = [m for m in final_state["messages"] if isinstance(m, ToolMessage)]
    assert any(tc["name"] == "Task" for m in ai_msgs for tc in (m.tool_calls or []))
    assert not any("DaltonTask" in str(m.tool_calls) for m in ai_msgs)
    assert any(m.name == "Task" for m in tool_msgs)

    # Every wire request to Muse never declares `Task`; Turn 2 replays `DaltonTask`
    assert not any(t.get("name") == "Task" for req in wire_requests for t in (req.get("tools") or []))
    main_reqs = [req for req in wire_requests if any(t.get("name") == "DaltonTask" for t in (req.get("tools") or []))]
    assert len(main_reqs) >= 2
    assert any(
        item.get("type") == "function_call" and item.get("name") == "DaltonTask"
        for item in main_reqs[1]["input"]
    )


def test_gemini_25_pro_oauth_notional_ref_resolves_without_missing_pricing_warning(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Historical gemini-2.5-pro-oauth notional_ref points to a priced Gemini Pro-tier model."""
    import logging

    from src.dalton.llm.notional_pricing import build_notional_price_index
    from src.llms import pricing_utils

    meta = load_dalton_meta()
    ref = meta["gemini-2.5-pro-oauth"]["notional_ref"]
    assert ref == "gemini-4-neon"

    monkeypatch.setattr(pricing_utils, "_WARNED_MISSING_PRICING", set())
    with caplog.at_level(logging.WARNING, logger="src.llms.pricing_utils"):
        ref_provider, ref_pricing_id = pricing_utils.resolve_pricing_identity(ref)
        ref_card = pricing_utils.find_model_pricing(ref_pricing_id, provider=ref_provider)
        idx = build_notional_price_index()

    assert ref_card is not None
    assert idx.get("gemini-2.5-pro-oauth") == {
        "input": 3.0,
        "output": 15.0,
        "cached_input": 0.15,
    }
    assert "gemini-3.1-pro-preview" not in caplog.text
    assert ref not in caplog.text
