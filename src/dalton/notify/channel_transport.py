"""Data-task report notification transport to the dedicated Dalton channel gateway.

Sends only ``(run_id, target)`` authenticated with ``INTERNAL_SERVICE_TOKEN`` to the
gateway's ``POST /internal/data-task-notifications`` endpoint and preserves uncertain
delivery outcomes so wrapping orchestration never converts an unknown send into ``failed``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import http.cookiejar
import logging
from typing import Any
from uuid import UUID

import httpx

from src.dalton.settings import (
    get_dalton_channel_gateway_url,
    get_internal_service_token,
    get_notify_http_timeout_s,
    redact_managed_tokens,
)

logger = logging.getLogger(__name__)

DATA_TASK_GATEWAY_PATH = "/internal/data-task-notifications"
AUTOMATION_GATEWAY_PATH = "/internal/automation-notifications"
FAILURE_NOTICE_GATEWAY_PATH = "/internal/failure-notices"

# Shared preflight-retry budget contract (§3.1 / weixin-gateway-contract.md):
# Gateway retries transient Weixin preflight `roster_lookup_error` (HTTP 503)
# in-process within a 180s total deadline per delivery; backend callers wait
# strictly longer (240s floor) so they do not time out prematurely into `unknown`.
WEIXIN_PREFLIGHT_RETRY_BUDGET_SECONDS = 180
GATEWAY_DELIVERY_READ_TIMEOUT_S = 240.0


def resolve_gateway_delivery_read_timeout_s(timeout_s: float | None = None) -> float:
    """Return a gateway HTTP read timeout strictly above the Weixin preflight retry ceiling."""
    default_s = max(
        GATEWAY_DELIVERY_READ_TIMEOUT_S,
        float(get_notify_http_timeout_s()) * 2.5,
    )
    if timeout_s is None:
        return default_s
    return max(GATEWAY_DELIVERY_READ_TIMEOUT_S, float(timeout_s))

UNCERTAIN_NOTIFY_ERROR_CODES: frozenset[str] = frozenset(
    {
        "delivery_uncertain",
        "unknown",
        "in_flight",
        "partial",
        "gateway_restarted",
    }
)


def is_uncertain_notify_error_code(error_code: str | None) -> bool:
    """Return ``True`` when ``error_code`` represents an indeterminate send that must not auto-resend."""
    cleaned = str(error_code or "").strip().lower()
    return cleaned in UNCERTAIN_NOTIFY_ERROR_CODES


def extract_target_uncertain_code(target: str, transport_res: Any) -> str | None:
    """Return an uncertain-delivery code from ``transport_res`` for ``target``, or ``None``."""
    if not isinstance(transport_res, Mapping):
        return None
    cleaned_target = str(target or "").strip()
    results = transport_res.get("results")
    if isinstance(results, list):
        for entry in results:
            if not isinstance(entry, Mapping):
                continue
            if str(entry.get("target") or "").strip() != cleaned_target:
                continue
            st = str(entry.get("status") or "").strip().lower()
            err = str(entry.get("error_code") or entry.get("code") or entry.get("error") or "").strip().lower()
            if entry.get("uncertain") is True or st in ("unknown", "partial", "in_flight") or is_uncertain_notify_error_code(err):
                return err if is_uncertain_notify_error_code(err) else "delivery_uncertain"

    top_status = str(transport_res.get("status") or "").strip().lower()
    top_code = str(transport_res.get("error_code") or transport_res.get("code") or "").strip().lower()
    if transport_res.get("uncertain") is True or top_status in ("unknown", "partial", "in_flight") or is_uncertain_notify_error_code(top_code):
        return top_code if is_uncertain_notify_error_code(top_code) else "delivery_uncertain"
    return None


def _build_ephemeral_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        follow_redirects=False,
        trust_env=False,
        cookies=http.cookiejar.CookieJar(
            policy=http.cookiejar.DefaultCookiePolicy(allowed_domains=[])
        ),
    )


async def dispatch_data_task_target_via_gateway(
    *,
    run_id: str,
    target: str,
    gateway_url: str | None = None,
    service_token: str | None = None,
    timeout_s: float | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Dispatch one ``(run_id, target)`` data-task notification through the Dalton channel gateway."""
    cleaned_run_id = str(run_id or "").strip()
    cleaned_target = str(target or "").strip()
    if not cleaned_run_id or not cleaned_target:
        return {
            "ok": False,
            "status": "failed",
            "uncertain": False,
            "status_code": 400,
            "error_code": "invalid_request",
            "results": [
                {
                    "target": cleaned_target,
                    "ok": False,
                    "status": "failed",
                    "error": "invalid_request",
                    "error_code": "invalid_request",
                }
            ],
        }

    from src.dalton.capabilities import is_channel_target_enabled

    if not is_channel_target_enabled(cleaned_target):
        return {
            "ok": False,
            "status": "failed",
            "uncertain": False,
            "status_code": 503,
            "error_code": "capability_disabled",
            "results": [
                {
                    "target": cleaned_target,
                    "ok": False,
                    "status": "failed",
                    "error": "capability_disabled",
                    "error_code": "capability_disabled",
                }
            ],
        }

    eff_token = (
        service_token if service_token is not None else get_internal_service_token()
    ).strip()
    if not eff_token:
        return {
            "ok": False,
            "status": "failed",
            "uncertain": False,
            "status_code": 503,
            "error_code": "service_token_unconfigured",
            "results": [
                {
                    "target": cleaned_target,
                    "ok": False,
                    "status": "failed",
                    "error": "service_token_unconfigured",
                    "error_code": "service_token_unconfigured",
                }
            ],
        }

    eff_base = (
        gateway_url if gateway_url is not None else get_dalton_channel_gateway_url()
    ).strip().rstrip("/")
    if not eff_base:
        return {
            "ok": False,
            "status": "failed",
            "uncertain": False,
            "status_code": 503,
            "error_code": "gateway_url_unconfigured",
            "results": [
                {
                    "target": cleaned_target,
                    "ok": False,
                    "status": "failed",
                    "error": "gateway_url_unconfigured",
                    "error_code": "gateway_url_unconfigured",
                }
            ],
        }

    eff_timeout_s = resolve_gateway_delivery_read_timeout_s(timeout_s)
    req_timeout = httpx.Timeout(eff_timeout_s, connect=min(5.0, eff_timeout_s))
    endpoint = f"{eff_base}{DATA_TASK_GATEWAY_PATH}"
    headers = {
        "X-Service-Token": eff_token,
        "Content-Type": "application/json",
    }
    body = {
        "run_id": cleaned_run_id,
        "target": cleaned_target,
    }

    owns_client = http_client is None
    client = http_client if http_client is not None else _build_ephemeral_client()
    try:
        resp = await client.post(
            endpoint,
            headers=headers,
            json=body,
            timeout=req_timeout,
        )
    except (
        httpx.ConnectError,
        httpx.ConnectTimeout,
        httpx.UnsupportedProtocol,
        httpx.InvalidURL,
    ) as conn_exc:
        code = type(conn_exc).__name__
        logger.warning(
            "Data-task gateway unreachable before send: run_id=%s error_type=%s",
            cleaned_run_id,
            code,
        )
        return {
            "ok": False,
            "status": "failed",
            "uncertain": False,
            "status_code": 0,
            "error_code": code,
            "results": [
                {
                    "target": cleaned_target,
                    "ok": False,
                    "status": "failed",
                    "error": code,
                    "error_code": code,
                }
            ],
        }
    except (httpx.TimeoutException, httpx.TransportError) as post_exc:
        logger.warning(
            "Data-task gateway response lost after request start (uncertain): run_id=%s error_type=%s",
            cleaned_run_id,
            type(post_exc).__name__,
        )
        return {
            "ok": False,
            "status": "unknown",
            "uncertain": True,
            "status_code": 0,
            "error_code": "delivery_uncertain",
            "results": [
                {
                    "target": cleaned_target,
                    "ok": False,
                    "status": "unknown",
                    "uncertain": True,
                    "error": "delivery_uncertain",
                    "error_code": "delivery_uncertain",
                }
            ],
        }
    finally:
        if owns_client:
            await client.aclose()

    try:
        parsed = resp.json()
    except ValueError:
        parsed = {}
    if not isinstance(parsed, Mapping):
        parsed = {}

    gw_status = str(parsed.get("status") or "").strip().lower()
    raw_code = str(parsed.get("code") or parsed.get("error_code") or "").strip()
    safe_code = redact_managed_tokens(raw_code)[:96] if raw_code else ""
    raw_message = str(parsed.get("message") or parsed.get("error") or "").strip()
    if not raw_message and isinstance(parsed.get("items"), list):
        for item in parsed["items"]:
            if isinstance(item, Mapping):
                item_msg = str(item.get("message") or item.get("error") or "").strip()
                if item_msg:
                    raw_message = item_msg
                    break
    raw_platform_code = str(parsed.get("platform_error_code") or "").strip()
    if not raw_platform_code and isinstance(parsed.get("items"), list):
        for item in parsed["items"]:
            if isinstance(item, Mapping):
                item_pcode = str(item.get("platform_error_code") or "").strip()
                if item_pcode:
                    raw_platform_code = item_pcode
                    break
    safe_platform_code = redact_managed_tokens(raw_platform_code)[:32] if raw_platform_code else ""
    safe_message = redact_managed_tokens(raw_message)[:256] if raw_message else ""

    if resp.status_code == 200 and gw_status == "sent":
        return {
            "ok": True,
            "status": "sent",
            "uncertain": False,
            "status_code": resp.status_code,
            "results": [
                {
                    "target": cleaned_target,
                    "ok": True,
                    "status": "sent",
                    "items_sent": parsed.get("items_sent"),
                    "items_total": parsed.get("items_total"),
                }
            ],
        }

    if gw_status == "skipped":
        skip_code = safe_code or "skipped"
        return {
            "ok": True,
            "status": "skipped",
            "uncertain": False,
            "status_code": resp.status_code,
            "results": [
                {
                    "target": cleaned_target,
                    "ok": False,
                    "skipped": True,
                    "status": "skipped",
                    "reason": skip_code,
                    "error_code": skip_code,
                }
            ],
        }

    if gw_status in ("unknown", "partial", "in_flight") or is_uncertain_notify_error_code(safe_code):
        uncertain_code = safe_code if is_uncertain_notify_error_code(safe_code) else "delivery_uncertain"
        return {
            "ok": False,
            "status": "unknown",
            "uncertain": True,
            "status_code": resp.status_code,
            "error_code": uncertain_code,
            "results": [
                {
                    "target": cleaned_target,
                    "ok": False,
                    "status": "unknown",
                    "uncertain": True,
                    "error": uncertain_code,
                    "error_code": uncertain_code,
                }
            ],
        }

    fail_code = safe_code or f"http_{resp.status_code}"
    fail_item: dict[str, Any] = {
        "target": cleaned_target,
        "ok": False,
        "status": "failed",
        "error": fail_code,
        "error_code": fail_code,
    }
    if safe_message:
        fail_item["error_message"] = safe_message
    if safe_platform_code:
        fail_item["platform_error_code"] = safe_platform_code
    fail_out: dict[str, Any] = {
        "ok": False,
        "status": "failed",
        "uncertain": False,
        "status_code": resp.status_code,
        "error_code": fail_code,
        "results": [fail_item],
    }
    if safe_message:
        fail_out["error_message"] = safe_message
    if safe_platform_code:
        fail_out["platform_error_code"] = safe_platform_code
    return fail_out


async def post_data_task_gateway_notify(
    targets: Sequence[str],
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
    """Dispatch data-task report targets via ``POST /internal/data-task-notifications``.

    Caller-provided ``text``, ``card``, and ``images`` arguments are intentionally ignored
    on the wire: the gateway fetches the validated delivery plan directly from the backend
    by ``(run_id, target)``.
    """
    _ = (text, card, images)
    cleaned_run_id = str(run_id or "").strip()
    aggregated_results: list[dict[str, Any]] = []
    all_ok = True
    any_uncertain = False
    last_status_code = 200
    first_error_code: str | None = None
    first_error_message: str | None = None
    first_platform_error_code: str | None = None

    for raw_target in targets:
        tgt = str(raw_target or "").strip()
        if not tgt:
            continue
        single = await dispatch_data_task_target_via_gateway(
            run_id=cleaned_run_id,
            target=tgt,
            gateway_url=gateway_url,
            service_token=service_token,
            timeout_s=timeout_s,
            http_client=http_client,
        )
        last_status_code = int(single.get("status_code") or 0)
        single_results = single.get("results")
        if isinstance(single_results, list):
            aggregated_results.extend(dict(r) for r in single_results if isinstance(r, Mapping))
        if single.get("uncertain") is True or single.get("status") == "unknown":
            any_uncertain = True
            all_ok = False
            if first_error_code is None:
                first_error_code = str(single.get("error_code") or "delivery_uncertain")
        elif single.get("ok") is not True:
            all_ok = False
            if first_error_code is None:
                first_error_code = str(single.get("error_code") or "target_failed")
            if first_error_message is None and single.get("error_message"):
                first_error_message = str(single.get("error_message"))
            if first_platform_error_code is None and single.get("platform_error_code"):
                first_platform_error_code = str(single.get("platform_error_code"))

    overall_status = "unknown" if any_uncertain else ("sent" if all_ok else "failed")
    out: dict[str, Any] = {
        "ok": all_ok and bool(aggregated_results),
        "status": overall_status,
        "uncertain": any_uncertain,
        "status_code": last_status_code,
        "results": aggregated_results,
    }
    if first_error_code:
        out["error_code"] = first_error_code
        out["error"] = first_error_code
    if first_error_message:
        out["error_message"] = first_error_message
    if first_platform_error_code:
        out["platform_error_code"] = first_platform_error_code
    return out


def _automation_transport_failure(
    *,
    target: str,
    error_code: str,
    status_code: int,
    uncertain: bool = False,
    error_message: str = "",
) -> dict[str, Any]:
    status = "unknown" if uncertain else "failed"
    item: dict[str, Any] = {
        "target": target,
        "ok": False,
        "status": status,
        "error": error_code,
        "error_code": error_code,
    }
    if error_message:
        item["error_message"] = error_message
    if uncertain:
        item["uncertain"] = True
    out: dict[str, Any] = {
        "ok": False,
        "status": status,
        "uncertain": uncertain,
        "status_code": status_code,
        "error_code": error_code,
        "results": [item],
    }
    if error_message:
        out["error_message"] = error_message
    return out


async def post_automation_gateway_notify(
    delivery_id: str,
    *,
    target: str,
    gateway_url: str | None = None,
    service_token: str | None = None,
    timeout_s: float | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """POST only ``{"delivery_id": ...}`` to ``/internal/automation-notifications``.

    ``target`` is the caller's notify target. It is placed on ``results[].target``
    so settlement can match the row. It is not sent on the wire.
    A connect failure before the request leaves is a certain ``failed``. A timeout
    after the request starts is ``delivery_uncertain``.
    """
    cleaned_target = str(target or "").strip()
    try:
        cleaned_id = str(UUID(str(delivery_id or "").strip()))
    except (ValueError, AttributeError, TypeError):
        cleaned_id = ""
    if not cleaned_id or not cleaned_target:
        return _automation_transport_failure(
            target=cleaned_target,
            error_code="invalid_request",
            status_code=400,
        )

    from src.dalton.capabilities import is_channel_target_enabled

    if not is_channel_target_enabled(cleaned_target):
        return {
            "ok": False,
            "status": "failed",
            "uncertain": False,
            "status_code": 503,
            "error_code": "capability_disabled",
            "results": [
                {
                    "target": cleaned_target,
                    "ok": False,
                    "status": "failed",
                    "error": "capability_disabled",
                    "error_code": "capability_disabled",
                }
            ],
        }

    eff_token = (
        service_token if service_token is not None else get_internal_service_token()
    ).strip()
    if not eff_token:
        return _automation_transport_failure(
            target=cleaned_target,
            error_code="service_token_unconfigured",
            status_code=503,
        )

    eff_base = (
        gateway_url if gateway_url is not None else get_dalton_channel_gateway_url()
    ).strip().rstrip("/")
    if not eff_base:
        return _automation_transport_failure(
            target=cleaned_target,
            error_code="gateway_url_unconfigured",
            status_code=503,
        )

    eff_timeout_s = resolve_gateway_delivery_read_timeout_s(timeout_s)
    req_timeout = httpx.Timeout(eff_timeout_s, connect=min(5.0, eff_timeout_s))
    endpoint = f"{eff_base}{AUTOMATION_GATEWAY_PATH}"
    headers = {
        "X-Service-Token": eff_token,
        "Content-Type": "application/json",
    }
    body = {"delivery_id": cleaned_id}

    owns_client = http_client is None
    client = http_client if http_client is not None else _build_ephemeral_client()
    try:
        resp = await client.post(
            endpoint,
            headers=headers,
            json=body,
            timeout=req_timeout,
        )
    except (
        httpx.ConnectError,
        httpx.ConnectTimeout,
        httpx.UnsupportedProtocol,
        httpx.InvalidURL,
    ) as conn_exc:
        code = type(conn_exc).__name__
        logger.warning(
            "Automation gateway unreachable before send: delivery_id=%s error_type=%s",
            cleaned_id,
            code,
        )
        return _automation_transport_failure(
            target=cleaned_target,
            error_code=code,
            status_code=0,
        )
    except (httpx.TimeoutException, httpx.TransportError):
        logger.warning(
            "Automation gateway response lost after request start (uncertain): delivery_id=%s",
            cleaned_id,
        )
        return _automation_transport_failure(
            target=cleaned_target,
            error_code="delivery_uncertain",
            status_code=0,
            uncertain=True,
        )
    finally:
        if owns_client:
            await client.aclose()

    try:
        parsed = resp.json()
    except ValueError:
        parsed = {}
    if not isinstance(parsed, Mapping):
        parsed = {}

    gw_status = str(parsed.get("status") or "").strip().lower()
    raw_code = str(parsed.get("code") or parsed.get("error_code") or "").strip()
    safe_code = redact_managed_tokens(raw_code)[:96] if raw_code else ""
    raw_message = str(parsed.get("message") or parsed.get("error") or "").strip()
    if not raw_message and isinstance(parsed.get("items"), list):
        for item in parsed["items"]:
            if isinstance(item, Mapping):
                item_msg = str(item.get("message") or item.get("error") or "").strip()
                if item_msg:
                    raw_message = item_msg
                    break
    safe_message = redact_managed_tokens(raw_message)[:256] if raw_message else ""

    if resp.status_code == 200 and gw_status == "sent":
        return {
            "ok": True,
            "status": "sent",
            "uncertain": False,
            "status_code": resp.status_code,
            "results": [
                {
                    "target": cleaned_target,
                    "ok": True,
                    "status": "sent",
                    "items_sent": parsed.get("items_sent"),
                    "items_total": parsed.get("items_total"),
                }
            ],
        }

    if gw_status == "skipped":
        skip_code = safe_code or "skipped"
        return {
            "ok": True,
            "status": "skipped",
            "uncertain": False,
            "status_code": resp.status_code,
            "results": [
                {
                    "target": cleaned_target,
                    "ok": False,
                    "skipped": True,
                    "status": "skipped",
                    "reason": skip_code,
                    "error_code": skip_code,
                }
            ],
        }

    if gw_status in ("unknown", "partial", "in_flight") or is_uncertain_notify_error_code(safe_code):
        uncertain_code = safe_code if is_uncertain_notify_error_code(safe_code) else "delivery_uncertain"
        return _automation_transport_failure(
            target=cleaned_target,
            error_code=uncertain_code,
            status_code=resp.status_code,
            uncertain=True,
        )

    fail_code = safe_code or f"http_{resp.status_code}"
    return _automation_transport_failure(
        target=cleaned_target,
        error_code=fail_code,
        status_code=resp.status_code,
        error_message=safe_message,
    )


async def post_failure_notice_gateway_notify(
    target_receipt_id: str,
    claim_token: str,
    *,
    target: str,
    gateway_url: str | None = None,
    service_token: str | None = None,
    timeout_s: float | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """POST ``{"target_receipt_id": ..., "claim_token": ...}`` to ``/internal/failure-notices``.

    Never logs ``claim_token`` or ``service_token``. Preserves ``partial`` so the receipt
    state machine converges partial sends without re-sending already-delivered chunks.
    """
    cleaned_target = str(target or "").strip()
    try:
        cleaned_id = str(UUID(str(target_receipt_id or "").strip()))
        cleaned_token = str(UUID(str(claim_token or "").strip()))
    except (ValueError, AttributeError, TypeError):
        cleaned_id = ""
        cleaned_token = ""
    if not cleaned_id or not cleaned_token or not cleaned_target:
        return _automation_transport_failure(
            target=cleaned_target,
            error_code="invalid_request",
            status_code=400,
        )

    from src.dalton.capabilities import is_channel_target_enabled

    if not is_channel_target_enabled(cleaned_target):
        return _automation_transport_failure(
            target=cleaned_target,
            error_code="capability_disabled",
            status_code=503,
        )

    eff_token = (
        service_token if service_token is not None else get_internal_service_token()
    ).strip()
    if not eff_token:
        return _automation_transport_failure(
            target=cleaned_target,
            error_code="service_token_unconfigured",
            status_code=503,
        )

    eff_base = (
        gateway_url if gateway_url is not None else get_dalton_channel_gateway_url()
    ).strip().rstrip("/")
    if not eff_base:
        return _automation_transport_failure(
            target=cleaned_target,
            error_code="gateway_url_unconfigured",
            status_code=503,
        )

    eff_timeout_s = resolve_gateway_delivery_read_timeout_s(timeout_s)
    req_timeout = httpx.Timeout(eff_timeout_s, connect=min(5.0, eff_timeout_s))
    endpoint = f"{eff_base}{FAILURE_NOTICE_GATEWAY_PATH}"
    headers = {
        "X-Service-Token": eff_token,
        "Content-Type": "application/json",
    }
    body = {
        "target_receipt_id": cleaned_id,
        "claim_token": cleaned_token,
    }

    owns_client = http_client is None
    client = http_client if http_client is not None else _build_ephemeral_client()
    try:
        resp = await client.post(
            endpoint,
            headers=headers,
            json=body,
            timeout=req_timeout,
        )
    except (
        httpx.ConnectError,
        httpx.ConnectTimeout,
        httpx.UnsupportedProtocol,
        httpx.InvalidURL,
    ) as conn_exc:
        code = type(conn_exc).__name__
        logger.warning(
            "Failure-notice gateway unreachable before send: target_receipt_id=%s error_type=%s",
            cleaned_id,
            code,
        )
        return _automation_transport_failure(
            target=cleaned_target,
            error_code=code,
            status_code=0,
        )
    except (httpx.TimeoutException, httpx.TransportError):
        logger.warning(
            "Failure-notice gateway response lost after request start (uncertain): target_receipt_id=%s",
            cleaned_id,
        )
        return _automation_transport_failure(
            target=cleaned_target,
            error_code="delivery_uncertain",
            status_code=0,
            uncertain=True,
        )
    finally:
        if owns_client:
            await client.aclose()

    try:
        parsed = resp.json()
    except ValueError:
        parsed = {}
    if not isinstance(parsed, Mapping):
        parsed = {}

    gw_status = str(parsed.get("status") or "").strip().lower()
    raw_code = str(parsed.get("code") or parsed.get("error_code") or "").strip()
    safe_code = redact_managed_tokens(raw_code)[:96] if raw_code else ""
    raw_message = str(parsed.get("message") or parsed.get("error") or "").strip()
    items = parsed.get("items") if isinstance(parsed.get("items"), list) else []
    if not raw_message:
        for item in items:
            if isinstance(item, Mapping):
                item_msg = str(item.get("message") or item.get("error") or "").strip()
                if item_msg:
                    raw_message = item_msg
                    break
    safe_message = redact_managed_tokens(raw_message)[:256] if raw_message else ""

    if resp.status_code == 200 and gw_status in ("sent", "partial"):
        return {
            "ok": True,
            "status": gw_status,
            "uncertain": False,
            "status_code": resp.status_code,
            "items_sent": parsed.get("items_sent"),
            "items_total": parsed.get("items_total"),
            "items": items,
            "results": [
                {
                    "target": cleaned_target,
                    "ok": True,
                    "status": gw_status,
                    "items_sent": parsed.get("items_sent"),
                    "items_total": parsed.get("items_total"),
                }
            ],
        }

    if gw_status in ("unknown", "in_flight") or (
        is_uncertain_notify_error_code(safe_code) and safe_code != "partial"
    ):
        uncertain_code = (
            safe_code if is_uncertain_notify_error_code(safe_code) else "delivery_uncertain"
        )
        return _automation_transport_failure(
            target=cleaned_target,
            error_code=uncertain_code,
            status_code=resp.status_code,
            uncertain=True,
        )

    fail_code = safe_code or f"http_{resp.status_code}"
    out = _automation_transport_failure(
        target=cleaned_target,
        error_code=fail_code,
        status_code=resp.status_code,
        error_message=safe_message,
    )
    if parsed.get("items_sent") is not None:
        out["items_sent"] = parsed.get("items_sent")
    if items:
        out["items"] = items
    return out
