"""Backend client for the channel gateway's Feishu OpenAPI proxy (`POST /internal/feishu/*`).

All Feishu HTTP runs inside ``dalton-channel-gateway``; the backend authenticates
with ``INTERNAL_SERVICE_TOKEN`` (``X-Service-Token``) and holds no Feishu app secret.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from src.dalton.settings import get_dalton_channel_gateway_url, get_internal_service_token

logger = logging.getLogger(__name__)

FEISHU_HTTP_TIMEOUT_S = 45.0

# Errors that occur after a connection was established and the request may have
# been transmitted/processed by the gateway (contrast with ConnectError/ConnectTimeout).
_POST_SEND_HTTP_ERRORS: tuple[type[httpx.HTTPError], ...] = (
    httpx.ReadTimeout,
    httpx.WriteTimeout,
    httpx.ReadError,
    httpx.WriteError,
    httpx.RemoteProtocolError,
    httpx.DecodingError,
    httpx.CloseError,
)

_UNCERTAIN_BRIDGE_ERRORS: frozenset[str] = frozenset(
    {
        "feishu_network_error",
        "feishu_invalid_response",
        "feishu_empty_error_response",
        "invalid_json",
    }
)


def is_uncertain_bridge_error(error_code: str | None, outcome: str | None = None) -> bool:
    """Return whether a gateway/Feishu failure leaves commit state unknown rather than definitely unwritten."""
    norm_outcome = str(outcome or "").strip().lower()
    if norm_outcome == "unknown":
        return True
    if norm_outcome == "rejected":
        return False
    if norm_outcome:
        return False
    code = str(error_code or "").strip()
    return code in _UNCERTAIN_BRIDGE_ERRORS or code.startswith(("feishu_http_5", "http_5"))


_CHANNEL_FEISHU_ROUTES: frozenset[str] = frozenset({"bot-info", "chats", "chat-member"})

FEISHU_ROUTES = frozenset(
    {
        "doc/read",
        "wiki/nodes",
        "wiki/node",
        "doc/create",
        "doc/append",
        # C1: re-grant only, scoped to docs registered by Dalton.
        "doc/grant",
        # notify-routes: the chat-sending bot's display name and its own chats,
        # for the settings page and route validation.
        "bot-info",
        "chats",
        # report targets: whether a member is in a Feishu group.
        "chat-member",
    }
)


class FeishuBridgeError(RuntimeError):
    """A `/internal/feishu/*` gateway call failed (transport failure or non-ok payload).

    ``payload`` carries the gateway's structured error body when one was
    parseable (e.g. `content_insert_failed` with `message`/`document_id`/`url`);
    callers surface it instead of a generic status error.
    """

    def __init__(self, error_code: str, detail: str = "", payload: dict[str, Any] | None = None) -> None:
        super().__init__(detail or error_code)
        self.error_code = error_code
        self.payload = payload or {}


_ERROR_MESSAGES: dict[str, str] = {
    "feishu_not_configured": "渠道网关未配置飞书应用凭据（请在集成凭据或渠道网关环境中配置 DALTON_FEISHU_APP_ID / DALTON_FEISHU_APP_SECRET）",
    "feishu_network_error": "无法连接飞书开放平台",
    "feishu_auth_failed": "飞书应用凭据无效",
    "wiki_node_not_found": "飞书 wiki 节点不存在",
    "markdown_convert_empty": "markdown 转换后没有可插入的内容块",
    "gateway_unconfigured": "渠道网关地址或内部服务令牌未配置",
    "gateway_starting": "渠道网关正在启动中，本次请求未写入，请稍后重试",
    "post_insert_failed": "正文已写入，请打开文档核对，不要重新创建",
    "bridge_unreachable": "无法连接渠道网关",
    "invalid_json": "渠道网关返回了无法解析的响应",
}


def describe_feishu_error(error_code: str) -> str:
    """Return a user-readable Chinese message for a gateway Feishu error code."""
    if error_code in _ERROR_MESSAGES:
        return _ERROR_MESSAGES[error_code]
    if error_code.startswith("feishu_http_"):
        return f"飞书接口返回错误（{error_code[len('feishu_http_') :]}）"
    if error_code.startswith("http_"):
        return f"渠道网关请求失败（{error_code}）"
    return f"飞书调用失败（{error_code}）"


async def post_bridge_feishu(route: str, body: dict[str, Any]) -> dict[str, Any]:
    """Call ``POST {channel_gateway}/internal/feishu/<route>`` with ``X-Service-Token``.

    Raises :class:`FeishuBridgeError` on disabled capability, unconfigured
    gateway/token, transport failure, non-2xx, or invalid JSON; never raises
    with token material. A 2xx payload with ``ok: false`` is returned as-is for
    the caller to interpret.
    """
    if route not in FEISHU_ROUTES:
        raise ValueError(f"Unknown feishu bridge route: {route!r}")
    from src.dalton.capabilities import CapabilityId, has_capability

    required_cap = (
        CapabilityId.CHANNEL_FEISHU
        if route in _CHANNEL_FEISHU_ROUTES
        else CapabilityId.FEISHU_DOCS
    )
    if not has_capability(required_cap):
        raise FeishuBridgeError("capability_disabled", f"{required_cap.value} capability is disabled")
    base_url = get_dalton_channel_gateway_url().rstrip("/")
    token = get_internal_service_token()
    if not base_url or not token:
        raise FeishuBridgeError(
            "gateway_unconfigured",
            "channel gateway URL or internal service token is not configured",
        )
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "X-Service-Token": token,
    }
    try:
        async with httpx.AsyncClient(timeout=FEISHU_HTTP_TIMEOUT_S, trust_env=False) as client:
            resp = await client.post(
                f"{base_url}/internal/feishu/{route}",
                json=body,
                headers=headers,
            )
    except httpx.HTTPError as exc:
        logger.warning("Feishu gateway call %s failed: %s", route, type(exc).__name__)
        err_payload: dict[str, Any] = {}
        if isinstance(exc, _POST_SEND_HTTP_ERRORS):
            err_payload["outcome"] = "unknown"
        raise FeishuBridgeError("bridge_unreachable", type(exc).__name__, payload=err_payload) from exc
    if resp.status_code == 401:
        raise FeishuBridgeError("bridge_unauthorized", "channel gateway rejected the service token")
    if not resp.is_success:
        # The gateway's error bodies are structured (error/message, and for
        # content_insert_failed also document_id/url/outcome) — carry them
        # through so the agent tool can tell the user exactly what happened.
        try:
            error_body = resp.json() if resp.content else {}
        except ValueError:
            error_body = {}
        if isinstance(error_body, dict):
            raw_err = str(error_body.get("error") or "").strip()
            raw_code = str(error_body.get("code") or "").strip()
            err_code = raw_err or raw_code
            if err_code:
                err_payload = dict(error_body)
                if not str(err_payload.get("outcome") or "").strip():
                    if err_code == "gateway_starting" or raw_code == "gateway_starting":
                        err_payload["outcome"] = "rejected"
                    elif (
                        is_uncertain_bridge_error(err_code)
                        # The gateway's 502 means Feishu was already called; its 503s
                        # (not configured, starting, no lease) are all returned before any call.
                        or resp.status_code == 502
                        or (not raw_err and resp.status_code >= 500)
                    ):
                        err_payload["outcome"] = "unknown"
                raise FeishuBridgeError(
                    err_code,
                    str(error_body.get("message") or error_body.get("detail") or "")[:200],
                    payload=err_payload,
                )
        unknown_payload = {"outcome": "unknown"} if resp.status_code >= 500 else {}
        raise FeishuBridgeError(f"http_{resp.status_code}", payload=unknown_payload)
    try:
        data = resp.json() if resp.content else {}
    except ValueError as exc:
        raise FeishuBridgeError("invalid_json", payload={"outcome": "unknown"}) from exc
    if not isinstance(data, dict):
        raise FeishuBridgeError("invalid_json", payload={"outcome": "unknown"})
    return data
