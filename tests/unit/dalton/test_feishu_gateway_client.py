"""Unit tests for the channel-gateway Feishu OpenAPI client, capability gating,
runtime-credentials snapshot, and default doc-create group grant."""

from __future__ import annotations

from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest

import src.dalton.deployment_credentials.snapshot as dc_snapshot
import src.dalton.feishu as feishu_mod
import src.dalton.tools.feishu_tools as feishu_tools_mod
from src.dalton.capabilities import CAPABILITY_SPECS, CapabilityId, effective_capabilities
from src.dalton.feishu import (
    FEISHU_HTTP_TIMEOUT_S,
    FEISHU_ROUTES,
    FeishuBridgeError,
    describe_feishu_error,
    is_uncertain_bridge_error,
    post_bridge_feishu,
)
from src.dalton.profile import DeploymentProfile
from src.dalton.settings import get_feishu_doc_grant_chat_id


_REAL_ASYNC_CLIENT = httpx.AsyncClient
_CHANNEL_FEISHU_ROUTES = ("bot-info", "chats", "chat-member")
_FEISHU_DOCS_ROUTES = (
    "doc/read",
    "wiki/nodes",
    "wiki/node",
    "doc/create",
    "doc/append",
    "doc/grant",
)


def _setup_gateway_env(
    monkeypatch: pytest.MonkeyPatch,
    *,
    gateway_url: str = "http://gateway.test:8962",
    service_token: str = "svc-secret-token-123",
    channel_gateway: bool = True,
    channel_feishu: bool = True,
    feishu_docs: bool = True,
    researchdata_bridge: bool = False,
) -> None:
    monkeypatch.setenv("DALTON_PROFILE", "core")
    monkeypatch.setenv("DALTON_ENABLED", "true")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "true" if channel_gateway else "false")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "true" if channel_feishu else "false")
    monkeypatch.setenv("DALTON_CAP_FEISHU_DOCS", "true" if feishu_docs else "false")
    monkeypatch.setenv("DALTON_CAP_RESEARCHDATA_BRIDGE", "true" if researchdata_bridge else "false")
    if gateway_url:
        monkeypatch.setenv("CHANNEL_GATEWAY_URL", gateway_url)
    else:
        monkeypatch.delenv("CHANNEL_GATEWAY_URL", raising=False)
    if service_token:
        monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", service_token)
    else:
        monkeypatch.delenv("INTERNAL_SERVICE_TOKEN", raising=False)


def _install_mock_httpx(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
) -> tuple[list[httpx.Request], list[dict[str, Any]]]:
    seen_requests: list[httpx.Request] = []
    client_kwargs: list[dict[str, Any]] = []

    def _wrapped_handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        return handler(request)

    def _factory(**kwargs: Any) -> httpx.AsyncClient:
        client_kwargs.append(dict(kwargs))
        return _REAL_ASYNC_CLIENT(
            transport=httpx.MockTransport(_wrapped_handler),
            timeout=kwargs.get("timeout"),
        )

    monkeypatch.setattr(
        feishu_mod.httpx,
        "AsyncClient",
        create_autospec(_REAL_ASYNC_CLIENT, side_effect=_factory),
    )
    return seen_requests, client_kwargs


@pytest.mark.asyncio
@pytest.mark.parametrize("route", sorted(FEISHU_ROUTES))
async def test_all_eight_routes_hit_channel_gateway_with_service_token(
    monkeypatch: pytest.MonkeyPatch,
    route: str,
) -> None:
    """All 8 Feishu routes POST to `{gateway}/internal/feishu/{route}` with X-Service-Token,
    even when RESEARCHDATA_BRIDGE is disabled."""
    _setup_gateway_env(monkeypatch, researchdata_bridge=False)
    seen_requests, client_kwargs = _install_mock_httpx(
        monkeypatch,
        lambda req: httpx.Response(200, json={"ok": True, "route": route}),
    )

    body = {"probe": route}
    res = await post_bridge_feishu(route, body)

    assert res == {"ok": True, "route": route}
    assert len(seen_requests) == 1
    req = seen_requests[0]
    assert req.method == "POST"
    assert str(req.url) == f"http://gateway.test:8962/internal/feishu/{route}"
    assert req.headers.get("content-type") == "application/json"
    assert req.headers.get("x-service-token") == "svc-secret-token-123"
    assert "authorization" not in req.headers
    assert "x-dalton-bridge-token" not in req.headers
    assert client_kwargs[0].get("timeout") == FEISHU_HTTP_TIMEOUT_S
    assert client_kwargs[0].get("trust_env") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("route", _CHANNEL_FEISHU_ROUTES)
async def test_channel_feishu_routes_blocked_when_channel_feishu_disabled(
    monkeypatch: pytest.MonkeyPatch,
    route: str,
) -> None:
    """`bot-info` and `chats` require CapabilityId.CHANNEL_FEISHU and make no HTTP call when off."""
    _setup_gateway_env(monkeypatch, channel_feishu=False, feishu_docs=True)
    seen_requests, _ = _install_mock_httpx(
        monkeypatch,
        lambda req: httpx.Response(200, json={"ok": True}),
    )

    with pytest.raises(FeishuBridgeError) as excinfo:
        await post_bridge_feishu(route, {})

    assert excinfo.value.error_code == "capability_disabled"
    assert "channel_feishu" in str(excinfo.value)
    assert seen_requests == []


@pytest.mark.asyncio
@pytest.mark.parametrize("route", _FEISHU_DOCS_ROUTES)
async def test_feishu_docs_routes_blocked_when_feishu_docs_disabled(
    monkeypatch: pytest.MonkeyPatch,
    route: str,
) -> None:
    """The 6 doc/wiki routes require CapabilityId.FEISHU_DOCS and make no HTTP call when off."""
    _setup_gateway_env(monkeypatch, channel_feishu=True, feishu_docs=False)
    seen_requests, _ = _install_mock_httpx(
        monkeypatch,
        lambda req: httpx.Response(200, json={"ok": True}),
    )

    with pytest.raises(FeishuBridgeError) as excinfo:
        await post_bridge_feishu(route, {})

    assert excinfo.value.error_code == "capability_disabled"
    assert "feishu_docs" in str(excinfo.value)
    assert seen_requests == []


@pytest.mark.asyncio
async def test_gateway_unconfigured_when_url_or_service_token_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing gateway URL or missing INTERNAL_SERVICE_TOKEN returns `gateway_unconfigured` with no HTTP call."""
    seen_requests, _ = _install_mock_httpx(
        monkeypatch,
        lambda req: httpx.Response(200, json={"ok": True}),
    )

    # 1. Missing INTERNAL_SERVICE_TOKEN
    _setup_gateway_env(monkeypatch, service_token="")
    with pytest.raises(FeishuBridgeError) as exc_no_tok:
        await post_bridge_feishu("doc/read", {"token": "doccn1"})
    assert exc_no_tok.value.error_code == "gateway_unconfigured"
    assert seen_requests == []

    # 2. Empty gateway base URL
    _setup_gateway_env(monkeypatch, service_token="svc-tok")
    monkeypatch.setattr(
        feishu_mod,
        "get_dalton_channel_gateway_url",
        create_autospec(feishu_mod.get_dalton_channel_gateway_url, return_value=""),
    )
    with pytest.raises(FeishuBridgeError) as exc_no_url:
        await post_bridge_feishu("bot-info", {})
    assert exc_no_url.value.error_code == "gateway_unconfigured"
    assert seen_requests == []


@pytest.mark.asyncio
async def test_uncertain_outcome_classification_and_post_insert_failed_committed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`is_uncertain_bridge_error` respects gateway `outcome` (`unknown` vs `rejected`),
    and treats `post_insert_failed` as body-committed (not uncertain/unknown)."""
    assert is_uncertain_bridge_error("content_insert_failed", outcome="unknown") is True
    assert is_uncertain_bridge_error("content_insert_failed", outcome="rejected") is False
    assert is_uncertain_bridge_error("feishu_network_error", outcome="rejected") is False
    assert is_uncertain_bridge_error("post_insert_failed") is False
    assert is_uncertain_bridge_error("feishu_http_400") is False

    _setup_gateway_env(monkeypatch)
    # 502 with outcome="rejected" keeps rejected (not overwritten with unknown)
    _install_mock_httpx(
        monkeypatch,
        lambda req: httpx.Response(
            502,
            json={
                "ok": False,
                "error": "content_insert_failed",
                "outcome": "rejected",
                "document_id": "doc1",
                "url": "https://feishu.cn/docx/doc1",
            },
        ),
    )
    with pytest.raises(FeishuBridgeError) as exc_rej:
        await post_bridge_feishu("doc/append", {"token": "doc1", "markdown": "x"})
    assert exc_rej.value.error_code == "content_insert_failed"
    assert exc_rej.value.payload.get("outcome") == "rejected"
    assert is_uncertain_bridge_error(
        exc_rej.value.error_code, outcome=exc_rej.value.payload.get("outcome")
    ) is False

    # 502 with outcome="unknown" preserves unknown
    _install_mock_httpx(
        monkeypatch,
        lambda req: httpx.Response(
            502,
            json={
                "ok": False,
                "error": "content_insert_failed",
                "outcome": "unknown",
                "document_id": "doc1",
                "url": "https://feishu.cn/docx/doc1",
            },
        ),
    )
    with pytest.raises(FeishuBridgeError) as exc_unk:
        await post_bridge_feishu("doc/append", {"token": "doc1", "markdown": "x"})
    assert exc_unk.value.payload.get("outcome") == "unknown"
    assert is_uncertain_bridge_error(
        exc_unk.value.error_code, outcome=exc_unk.value.payload.get("outcome")
    ) is True

    # 200 ok:false post_insert_failed -> preserves doc metadata and does NOT mark outcome="unknown"
    normalized = feishu_tools_mod._normalize_bridge_write_failure(
        {
            "ok": False,
            "error": "post_insert_failed",
            "document_id": "doc1",
            "url": "https://feishu.cn/docx/doc1",
            "node_token": "wik1",
            "space_id": "sp1",
            "detail": "feishu_network_error",
            "message": "正文已写入，但文档回读失败",
        }
    )
    assert normalized["ok"] is False
    assert normalized["error"] == "post_insert_failed"
    assert normalized["document_id"] == "doc1"
    assert normalized["url"] == "https://feishu.cn/docx/doc1"
    assert normalized["node_token"] == "wik1"
    assert normalized["space_id"] == "sp1"
    assert "正文已写入" in normalized["message"]
    assert "outcome" not in normalized

    # Default message when gateway omits message
    normalized_default = feishu_tools_mod._normalize_bridge_write_failure(
        {
            "ok": False,
            "error": "post_insert_failed",
            "document_id": "doc2",
            "url": "https://feishu.cn/docx/doc2",
        }
    )
    assert "正文已写入，请打开文档核对" in normalized_default["message"]
    assert "https://feishu.cn/docx/doc2" in normalized_default["message"]
    assert "outcome" not in normalized_default


@pytest.mark.asyncio
async def test_gateway_starting_503_is_rejected_while_other_5xx_stay_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gateway 503 with `code: "gateway_starting"` is pre-Feishu and classified `rejected`,
    while other 5xx responses stay uncertain (`unknown`)."""
    _setup_gateway_env(monkeypatch)

    # 1. Pre-lease 503 with `code: "gateway_starting"` (no `error` field)
    _install_mock_httpx(
        monkeypatch,
        lambda req: httpx.Response(
            503,
            json={
                "ok": False,
                "code": "gateway_starting",
                "detail": "Gateway is acquiring deployment lease; retry shortly.",
            },
        ),
    )
    with pytest.raises(FeishuBridgeError) as exc_start:
        await post_bridge_feishu("doc/create", {"title": "T", "markdown": "M"})
    assert exc_start.value.error_code == "gateway_starting"
    assert exc_start.value.payload.get("outcome") == "rejected"
    assert is_uncertain_bridge_error(
        exc_start.value.error_code, outcome=exc_start.value.payload.get("outcome")
    ) is False
    assert "未写入" in describe_feishu_error("gateway_starting")

    # 2. Pre-create lease loss 503 carrying both `code: "gateway_starting"` and `error: "gateway_lease_lost"`
    _install_mock_httpx(
        monkeypatch,
        lambda req: httpx.Response(
            503,
            json={
                "ok": False,
                "code": "gateway_starting",
                "error": "gateway_lease_lost",
                "detail": "Gateway lease lost before document creation.",
            },
        ),
    )
    with pytest.raises(FeishuBridgeError) as exc_lease:
        await post_bridge_feishu("doc/create", {"title": "T", "markdown": "M"})
    assert exc_lease.value.error_code == "gateway_lease_lost"
    assert exc_lease.value.payload.get("outcome") == "rejected"
    assert is_uncertain_bridge_error(
        exc_lease.value.error_code, outcome=exc_lease.value.payload.get("outcome")
    ) is False

    # 3. Other 5xx with a non-gateway_starting `code` field stays uncertain
    _install_mock_httpx(
        monkeypatch,
        lambda req: httpx.Response(
            503,
            json={
                "ok": False,
                "code": "backend_unavailable",
                "detail": "Gateway degraded.",
            },
        ),
    )
    with pytest.raises(FeishuBridgeError) as exc_other_code:
        await post_bridge_feishu("doc/append", {"token": "doc1", "markdown": "M"})
    assert exc_other_code.value.error_code == "backend_unavailable"
    assert exc_other_code.value.payload.get("outcome") == "unknown"
    assert is_uncertain_bridge_error(
        exc_other_code.value.error_code, outcome=exc_other_code.value.payload.get("outcome")
    ) is True

    # 3b. A 502 carrying an `error` but no `outcome` means Feishu was already called
    _install_mock_httpx(
        monkeypatch,
        lambda req: httpx.Response(
            502,
            json={"ok": False, "error": "feishu_create_failed", "message": "missing document_id"},
        ),
    )
    with pytest.raises(FeishuBridgeError) as exc_502:
        await post_bridge_feishu("doc/create", {"title": "T", "markdown": "M"})
    assert exc_502.value.error_code == "feishu_create_failed"
    assert exc_502.value.payload.get("outcome") == "unknown"

    # 4. Plain 503 without error/code stays http_503 + outcome="unknown"
    _install_mock_httpx(
        monkeypatch,
        lambda req: httpx.Response(503, text="service unavailable"),
    )
    with pytest.raises(FeishuBridgeError) as exc_plain_503:
        await post_bridge_feishu("doc/append", {"token": "doc1", "markdown": "M"})
    assert exc_plain_503.value.error_code == "http_503"
    assert exc_plain_503.value.payload.get("outcome") == "unknown"
    assert is_uncertain_bridge_error(
        exc_plain_503.value.error_code, outcome=exc_plain_503.value.payload.get("outcome")
    ) is True


@pytest.mark.asyncio
async def test_doc_create_content_insert_failed_copy_distinguishes_unknown_vs_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`doc/create` `content_insert_failed` must warn about possible partial write when
    `outcome="unknown"` (never saying "正文没写进去"), and say unwritten only for `rejected`."""
    import json as _json

    async def _raise_unknown(route: str, body: dict[str, Any]) -> dict[str, Any]:
        raise FeishuBridgeError(
            "content_insert_failed",
            "文档已创建，正文可能已部分写入",
            payload={
                "ok": False,
                "error": "content_insert_failed",
                "outcome": "unknown",
                "detail": "feishu_network_error: read timeout",
                "document_id": "doccnPartial1",
                "url": "https://feishu.cn/docx/doccnPartial1",
            },
        )

    monkeypatch.setattr(
        feishu_tools_mod,
        "post_bridge_feishu",
        create_autospec(post_bridge_feishu, side_effect=_raise_unknown),
    )
    res_unknown_raw = await feishu_tools_mod._bridge("doc/create", {"title": "T", "markdown": "M"})
    assert isinstance(res_unknown_raw, str)
    res_unknown = _json.loads(res_unknown_raw)
    assert res_unknown["ok"] is False
    assert res_unknown["error"] == "content_insert_failed"
    assert res_unknown["outcome"] == "unknown"
    assert res_unknown["url"] == "https://feishu.cn/docx/doccnPartial1"
    assert "可能已部分写入，请先打开文档核对，不要重新创建" in res_unknown["message"]
    assert "https://feishu.cn/docx/doccnPartial1" in res_unknown["message"]
    assert "正文没写进去" not in res_unknown["message"]

    async def _raise_rejected(route: str, body: dict[str, Any]) -> dict[str, Any]:
        raise FeishuBridgeError(
            "content_insert_failed",
            "document created but its body was NOT written",
            payload={
                "ok": False,
                "error": "content_insert_failed",
                "outcome": "rejected",
                "detail": "feishu_http_400: invalid block",
                "document_id": "doccnEmpty1",
                "url": "https://feishu.cn/docx/doccnEmpty1",
            },
        )

    monkeypatch.setattr(
        feishu_tools_mod,
        "post_bridge_feishu",
        create_autospec(post_bridge_feishu, side_effect=_raise_rejected),
    )
    res_rejected_raw = await feishu_tools_mod._bridge("doc/create", {"title": "T", "markdown": "M"})
    assert isinstance(res_rejected_raw, str)
    res_rejected = _json.loads(res_rejected_raw)
    assert res_rejected["ok"] is False
    assert res_rejected["error"] == "content_insert_failed"
    assert res_rejected["outcome"] == "rejected"
    assert "文档已创建但正文没写进去" in res_rejected["message"]
    assert "https://feishu.cn/docx/doccnEmpty1" in res_rejected["message"]


def test_error_messages_reference_channel_gateway_not_researchdata_bridge() -> None:
    for code in ("bridge_unreachable", "invalid_json", "feishu_not_configured", "gateway_unconfigured", "http_502"):
        msg = describe_feishu_error(code)
        assert "researchdata bridge" not in msg.lower()
        assert "渠道网关" in msg


@pytest.mark.asyncio
async def test_doc_create_grant_chat_id_from_dedicated_env_var(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`doc/create` sends `grant_chat_id` only when DALTON_FEISHU_DOC_GRANT_CHAT_ID is configured
    (supporting bare `oc_` or `feishu:chat:<id>`), never reusing DALTON_EVE_TRACKING_CHAT_ID."""
    import src.dalton.database.channel_gateway as cg_mod
    from src.server.database import user as user_db

    captured: list[tuple[str, dict[str, Any]]] = []

    async def _fake_post(route: str, body: dict[str, Any]) -> dict[str, Any]:
        captured.append((route, dict(body)))
        return {"ok": True, "document_id": "docNew1", "title": body.get("title", "")}

    monkeypatch.setattr(
        feishu_tools_mod,
        "post_bridge_feishu",
        create_autospec(post_bridge_feishu, side_effect=_fake_post),
    )
    monkeypatch.setattr(
        user_db,
        "get_user",
        create_autospec(user_db.get_user, return_value={"user_id": "u-1", "email": ""}),
    )
    monkeypatch.setattr(
        cg_mod,
        "get_feishu_open_id_for_user",
        create_autospec(cg_mod.get_feishu_open_id_for_user, return_value=""),
    )

    # 1. Unset DALTON_FEISHU_DOC_GRANT_CHAT_ID (even with DALTON_EVE_TRACKING_CHAT_ID set) -> omitted
    monkeypatch.delenv("DALTON_FEISHU_DOC_GRANT_CHAT_ID", raising=False)
    monkeypatch.setenv("DALTON_EVE_TRACKING_CHAT_ID", "oc_tracking_only_should_not_be_used")
    assert get_feishu_doc_grant_chat_id() == ""

    res1 = await feishu_tools_mod.create_feishu_doc_on_server(
        user_id="u-1", title="T1", markdown="# body"
    )
    assert res1["ok"] is True
    assert "grant_chat_id" not in captured[-1][1]

    # 2. Bare oc_ id -> forwarded as-is
    monkeypatch.setenv("DALTON_FEISHU_DOC_GRANT_CHAT_ID", "oc_doc_grant_bare_123456")
    assert get_feishu_doc_grant_chat_id() == "oc_doc_grant_bare_123456"

    res2 = await feishu_tools_mod.create_feishu_doc_on_server(
        user_id="u-1", title="T2", markdown="# body"
    )
    assert res2["ok"] is True
    assert captured[-1][1]["grant_chat_id"] == "oc_doc_grant_bare_123456"

    # 3. Prefixed `feishu:chat:<id>` -> normalized to bare id
    monkeypatch.setenv("DALTON_FEISHU_DOC_GRANT_CHAT_ID", "feishu:chat:oc_doc_grant_prefixed_789")
    assert get_feishu_doc_grant_chat_id() == "oc_doc_grant_prefixed_789"

    res3 = await feishu_tools_mod.create_feishu_doc_on_server(
        user_id="u-1", title="T3", markdown="# body"
    )
    assert res3["ok"] is True
    assert captured[-1][1]["grant_chat_id"] == "oc_doc_grant_prefixed_789"


def test_feishu_docs_depends_on_channel_gateway_not_researchdata_bridge() -> None:
    """`CapabilityId.FEISHU_DOCS` depends on CHANNEL_GATEWAY, not RESEARCHDATA_BRIDGE."""
    assert CAPABILITY_SPECS[CapabilityId.FEISHU_DOCS].depends_on == (
        CapabilityId.CHANNEL_GATEWAY,
    )

    caps_bridge_only = effective_capabilities(
        profile=DeploymentProfile.CORE,
        environ={
            "DALTON_CAP_RESEARCHDATA_BRIDGE": "true",
            "DALTON_CAP_FEISHU_DOCS": "true",
        },
        dalton_enabled=True,
    )
    assert CapabilityId.RESEARCHDATA_BRIDGE in caps_bridge_only
    assert CapabilityId.FEISHU_DOCS not in caps_bridge_only

    caps_gateway_only = effective_capabilities(
        profile=DeploymentProfile.CORE,
        environ={
            "DALTON_CAP_CHANNEL_GATEWAY": "true",
            "DALTON_CAP_FEISHU_DOCS": "true",
        },
        dalton_enabled=True,
    )
    assert CapabilityId.RESEARCHDATA_BRIDGE not in caps_gateway_only
    assert CapabilityId.CHANNEL_GATEWAY in caps_gateway_only
    assert CapabilityId.FEISHU_DOCS in caps_gateway_only


def test_runtime_credentials_snapshot_exports_feishu_creds_for_feishu_docs_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When CHANNEL_FEISHU is off but FEISHU_DOCS is on, gateway still receives app_id/app_secret
    while keeping inbound `feishu.enabled=False`."""
    monkeypatch.setenv("DALTON_PROFILE", "core")
    monkeypatch.setenv("DALTON_ENABLED", "true")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "true")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "false")
    monkeypatch.setenv("DALTON_CAP_FEISHU_DOCS", "true")
    monkeypatch.setenv("DALTON_FEISHU_ENABLED", "true")

    fake_group = dc_snapshot.CredentialGroupResult(
        group="feishu_app",
        source="saved",
        revision=1,
        ready=True,
        values={
            "DALTON_FEISHU_APP_ID": "cli_docs_only_app",
            "DALTON_FEISHU_APP_SECRET": "sec_docs_only_secret",
        },
    )
    orig_get_group = dc_snapshot.get_credential_group

    def _fake_get_group(name: str) -> dc_snapshot.CredentialGroupResult:
        if name == "feishu_app":
            return fake_group
        return dc_snapshot.CredentialGroupResult(
            group=name, source="unset", revision=0, ready=False, values={}
        )

    monkeypatch.setattr(
        dc_snapshot,
        "get_credential_group",
        create_autospec(orig_get_group, side_effect=_fake_get_group),
    )

    payload_docs_only = dc_snapshot.build_channel_gateway_runtime_credentials()
    assert payload_docs_only["feishu"] == {
        "enabled": False,
        "app_id": "cli_docs_only_app",
        "app_secret": "sec_docs_only_secret",
    }

    # Both CHANNEL_FEISHU and FEISHU_DOCS off -> credentials withheld
    monkeypatch.setenv("DALTON_CAP_FEISHU_DOCS", "false")
    payload_both_off = dc_snapshot.build_channel_gateway_runtime_credentials()
    assert payload_both_off["feishu"] == {
        "enabled": False,
        "app_id": "",
        "app_secret": "",
    }


def test_runtime_credentials_adapter_switch_follows_capability_when_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An adapter switch never saved follows its channel capability; an explicit false still wins."""
    monkeypatch.setenv("DALTON_PROFILE", "core")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "true")
    for ch in ("FEISHU", "DISCORD", "WEIXIN"):
        monkeypatch.setenv(f"DALTON_CAP_CHANNEL_{ch}", "true")
        monkeypatch.delenv(f"DALTON_{ch}_ENABLED", raising=False)

    payload = dc_snapshot.build_channel_gateway_runtime_credentials()
    assert payload["feishu"]["enabled"] is True
    assert payload["discord"]["enabled"] is True
    assert payload["weixin"]["enabled"] is True

    monkeypatch.setenv("DALTON_DISCORD_ENABLED", "false")
    assert dc_snapshot.build_channel_gateway_runtime_credentials()["discord"]["enabled"] is False

    monkeypatch.setenv("DALTON_CAP_CHANNEL_WEIXIN", "false")
    assert dc_snapshot.build_channel_gateway_runtime_credentials()["weixin"]["enabled"] is False


def test_admin_effective_value_matches_runtime_payload_for_adapter_switches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Settings page and gateway payload read an unsaved adapter switch the same way."""
    from src.dalton.settings import resolve_runtime_boolean_setting

    monkeypatch.setenv("DALTON_PROFILE", "core")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_GATEWAY", "true")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_DISCORD", "true")
    monkeypatch.delenv("DALTON_DISCORD_ENABLED", raising=False)
    assert resolve_runtime_boolean_setting("DALTON_DISCORD_ENABLED") is True
    assert dc_snapshot.build_channel_gateway_runtime_credentials()["discord"]["enabled"] is True

    monkeypatch.setenv("DALTON_DISCORD_ENABLED", "false")
    assert resolve_runtime_boolean_setting("DALTON_DISCORD_ENABLED") is False
    assert dc_snapshot.build_channel_gateway_runtime_credentials()["discord"]["enabled"] is False

    monkeypatch.setenv("DALTON_DISCORD_ENABLED", "")
    monkeypatch.setenv("DALTON_CAP_CHANNEL_DISCORD", "false")
    assert resolve_runtime_boolean_setting("DALTON_DISCORD_ENABLED") is False
    assert dc_snapshot.build_channel_gateway_runtime_credentials()["discord"]["enabled"] is False
