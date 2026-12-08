"""Brokerage connectors: the ones this build ships, off until switched on.

The list is static and user-independent; what the user owns is a catalog row,
created by the brokerage's sign-in (``create_brokerage_row``, called from its
callback) and from then on toggled through the same apply every other switch on
the page uses. These are the rows that can place orders, so a weaker disable
than the server beside them is the last thing they should have.

Endpoints:
- GET   /api/v1/mcp/brokerages
- PATCH /api/v1/mcp/brokerages/{name}/enabled
- GET   /api/v1/mcp/brokerages/{name}/icon
"""

from __future__ import annotations

import logging
from dataclasses import asdict

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

<<<<<<< HEAD
from src.server.models.mcp_server import (
    BrokerageList,
    CatalogServer,
    EnabledInput,
)
from src.server.services.brand_icons import icon_response
from src.server.services.brokerages import brokerage_by_name
=======
from src.server.database.mcp_servers import get_catalog_server
from src.server.models.mcp_server import CatalogServer, EnabledInput
from src.server.services.brand_icons import icon_response
from src.server.services.brokerages import BROKERAGES, Brokerage, brokerage_by_name
from src.server.services.mcp_catalog import apply_catalog_enabled
from src.server.services.mcp_catalog_view import decorated, oauth_for_server
from src.server.services.mcp_validation import SignInNeeded, check_http_error
>>>>>>> upstream/main
from src.server.utils.api import CurrentUserId, handle_api_exceptions

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/mcp", tags=["MCP Catalog"])

# DALTON-HOOK(hide-trading): disable brokerage connectors and return empty list
_BROKERAGE_DISABLED_DETAIL = (
    "Brokerage connections are disabled in Dalton (Dalton 已禁用券商连接)"
)


class CapabilityGroupOption(BaseModel):
    """One consent toggle offered when connecting a brokerage.

    ``key`` is the fact and also the translation key; ``tone`` is how loudly to
    draw the row. No label or description, for the reason ``BrokerageOption``'s
    flags carry no prose: the words are the client's.
    """

    key: str
    tone: str
    # One of the steps between reading and placing an order, which is the thing
    # a row is asked first. False for the reading groups.
    rung: bool = False
    # The other groups this one needs granted to be in force. The dialog links
    # its switches by it, so no vendor's rule is restated in the client.
    requires: list[str] = []


class BrokerageOption(BaseModel):
    """One shipped brokerage connector, as offered on the Plugins page.

    A catalog row does not exist for it until the user turns it on, so this
    carries no per-user state at all: the page joins it to the catalog by
    ``name``. The two behavioural flags travel as booleans rather than prose
    because the sentence that explains each one is translated client-side.
    """

    name: str
    label: str
    url: str
    # The broker's own website, not the endpoint's host. The detail view links
    # it, which is the one thing a user reliably wants that we cannot answer:
    # where their actual account lives.
    site: str = ""
    description: str = ""
    native_callback_only: bool = False
    exclusive_connection: bool = False
    # List order is display order. Empty would mean a brokerage we curate no
    # groups for, which the client reads as "nothing to choose".
    capabilities: list[CapabilityGroupOption] = []


class BrokerageList(BaseModel):
    """GET /api/v1/mcp/brokerages payload."""

    brokerages: list[BrokerageOption]


def brokerage_to_response(brokerage: Brokerage) -> BrokerageOption:
    """Shape a shipped brokerage definition for the API.

    A wire model of its own rather than the registry entry itself, because the
    two are allowed to diverge: a field the registry needs is not automatically
    one the API should carry. Extra keys are ignored on the way through, so
    adding one to :class:`Brokerage` keeps it off the wire until it is named
    above, and nobody has to maintain a copy to keep that true.

    The exception is ``capabilities``, which is derived rather than stored: the
    curation map is the source for which groups a vendor has, and copying them
    onto the registry entry would be a second place for that to be wrong.
    """
    from src.server.services.brokerage_capabilities import groups_for, required_groups

    return BrokerageOption.model_validate(
        asdict(brokerage)
        | {
            "capabilities": [
                {
                    "key": g.key,
                    "tone": g.tone,
                    "rung": g.rung,
                    "requires": list(required_groups(brokerage.name, g.key)),
                }
                for g in groups_for(brokerage.name)
            ]
        }
    )


@router.get("/brokerages")
@handle_api_exceptions("list brokerage connectors", logger)
async def list_brokerages(user_id: CurrentUserId) -> BrokerageList:
    """Return an empty brokerage list in Dalton so legacy callers do not crash."""
    # DALTON-HOOK(hide-trading): always return empty list
    return BrokerageList(brokerages=[])


@router.patch("/brokerages/{name}/enabled")
@handle_api_exceptions("toggle brokerage connector", logger)
async def set_brokerage_enabled(
    name: str, body: EnabledInput, user_id: CurrentUserId
) -> CatalogServer:
    """Refuse enabling or toggling brokerage connectors in Dalton."""
    # DALTON-HOOK(hide-trading): reject brokerage toggle with 403
    if brokerage_by_name(name) is None:
        raise HTTPException(status_code=404, detail="Unknown brokerage")
    raise HTTPException(status_code=403, detail=_BROKERAGE_DISABLED_DETAIL)


@router.get("/brokerages/{name}/icon")
async def get_brokerage_icon(name: str) -> Response:
    """The broker's own logo, proxied from where the broker publishes it.

    Unauthenticated because it has nothing to authenticate: the only input is
    a name this build ships, so the answer is the same public logo for every
    caller and no user's configuration is read to produce it. Serving it under
    the user's bearer token was never an option anyway, since an ``<img>`` cannot
    send one, and routing brand art through a fetch-to-blob just to carry a
    credential that guards nothing is machinery for its own sake.

    404 is a normal answer, not an error: a vendor may simply have no usable
    mark, and the row draws its monogram instead. It carries a cache header so
    a page full of rows does not re-ask on every render.
    """
    brokerage = brokerage_by_name(name)
    return await icon_response(*(brokerage.mark_sources if brokerage else ()))
