"""Internal backend token-exchange route for market-digest Feishu mail ingest (§4.1(2) item 3).

Mounted at ``POST /api/v1/dalton/internal/market-digest/mail-token``, protected by
``CapabilityId.FUND_AUTOMATIONS`` and ``X-Dalton-Bridge-Token``. Never logs tokens.
"""

from __future__ import annotations

import hmac
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from src.dalton.capabilities import CapabilityId, require_capability_dep
from src.dalton.integrations.feishu_mail import (
    FeishuAppCredentialsNotReadyError,
    FeishuMailAPIError,
    FeishuPublicMailboxClientProtocol,
    FeishuPublicMailboxNotConfiguredError,
    get_feishu_public_mailbox_client,
)
from src.dalton.integrations.market_digest_mail import (
    MailExchangeError,
    exchange_market_digest_mail_token,
)
from src.dalton.settings import (
    get_dalton_bridge_admin_token,
    get_dalton_research_admin_token,
)

logger = logging.getLogger(__name__)

_NO_STORE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
}

router = APIRouter(
    prefix="/api/v1/dalton/internal/market-digest",
    tags=["Dalton Market Digest Mail"],
    dependencies=[Depends(require_capability_dep(CapabilityId.FUND_AUTOMATIONS))],
)


class MarketDigestMailTokenRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mail_exchange_handle: str
    refresh_user: bool = False
    refresh_tenant: bool = False
    check_only: bool = False
    seen_auth_epoch: int | None = None
    seen_token_generation: int | None = None


def get_router_public_mailbox_client() -> FeishuPublicMailboxClientProtocol:
    return get_feishu_public_mailbox_client()


def get_router_feishu_oauth_client() -> Any:
    return None


def _token_matches(presented: str, expected: str) -> bool:
    if not presented or not expected:
        return False
    return hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8"))


def _verify_bridge_token(request: Request) -> None:
    research_expected = get_dalton_research_admin_token()
    bridge_expected = get_dalton_bridge_admin_token()
    if not research_expected and not bridge_expected:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "bridge_not_configured",
                "message": "DALTON_RESEARCH_ADMIN_TOKEN and DALTON_BRIDGE_ADMIN_TOKEN are not configured.",
            },
        )
    research_hdr = (request.headers.get("X-Dalton-Research-Admin-Token") or "").strip()
    bridge_hdr = (request.headers.get("X-Dalton-Bridge-Token") or "").strip()
    bearer = ""
    auth = (request.headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        bearer = auth[7:].strip()

    research_ok = False
    if research_expected:
        candidate = research_hdr or ("" if bridge_hdr else bearer)
        if _token_matches(candidate, research_expected):
            research_ok = True

    bridge_ok = False
    if bridge_expected:
        candidate = bridge_hdr or ("" if research_hdr else bearer)
        if _token_matches(candidate, bridge_expected):
            bridge_ok = True

    if not (research_ok or bridge_ok):
        raise HTTPException(
            status_code=401,
            detail={
                "code": "invalid_bridge_token",
                "message": "Missing or invalid research/bridge admin token.",
            },
        )


@router.post("/mail-token")
async def market_digest_mail_token_endpoint(
    payload: MarketDigestMailTokenRequest,
    request: Request,
) -> JSONResponse:
    """Verify running execution & auth epoch, and independently refresh user/tenant tokens."""
    _verify_bridge_token(request)
    try:
        result = await exchange_market_digest_mail_token(
            mail_exchange_handle=payload.mail_exchange_handle,
            refresh_user=payload.refresh_user,
            refresh_tenant=payload.refresh_tenant,
            check_only=payload.check_only,
            seen_auth_epoch=payload.seen_auth_epoch,
            seen_token_generation=payload.seen_token_generation,
            public_client=get_router_public_mailbox_client(),
            feishu_oauth_client=get_router_feishu_oauth_client(),
        )
    except MailExchangeError as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"ok": False, "code": exc.code, "message": exc.message},
            headers=_NO_STORE_HEADERS,
        )
    except FeishuPublicMailboxNotConfiguredError:
        return JSONResponse(
            status_code=503,
            content={
                "ok": False,
                "code": "public_mailbox_not_configured",
                "message": "DALTON_FEISHU_PUBLIC_MAILBOX_ID is not configured.",
            },
            headers=_NO_STORE_HEADERS,
        )
    except FeishuAppCredentialsNotReadyError:
        return JSONResponse(
            status_code=503,
            content={
                "ok": False,
                "code": "feishu_app_not_configured",
                "message": "Feishu app credentials are not configured.",
            },
            headers=_NO_STORE_HEADERS,
        )
    except FeishuMailAPIError as exc:
        logger.warning(
            "[market-digest-mail-token] Feishu API error status=%s code=%s",
            exc.status_code,
            exc.code,
        )
        return JSONResponse(
            status_code=502,
            content={
                "ok": False,
                "code": "feishu_upstream_error",
                "message": "Feishu tenant token refresh failed.",
            },
            headers=_NO_STORE_HEADERS,
        )
    return JSONResponse(status_code=200, content=result, headers=_NO_STORE_HEADERS)
