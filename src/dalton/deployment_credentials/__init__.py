"""Dalton deployment-level integration credentials package.

Exports the authoritative §2.3 read contract consumed across personal integrations,
the internal Feishu compatibility endpoint, channel gateway sync, FMP market data,
Firecrawl key pool, plugin marketplace, and APNs push.
"""

from __future__ import annotations

from src.dalton.deployment_credentials.catalog import DEFAULT_MAX_BATCH
from src.dalton.deployment_credentials.snapshot import (
    CredentialGroupResult,
    CredentialSnapshot,
    CredentialSource,
    FirecrawlKeyPoolSnapshot,
    MarketplaceCredentialSnapshot,
    build_channel_gateway_runtime_credentials,
    feishu_app_ready,
    get_credential_group,
    get_feishu_event_credentials,
    get_marketplace_credentials,
    google_oauth_ready,
    marketplace_url_host,
    resolve_credential_group,
    resolve_feishu_app_credentials,
    resolve_firecrawl_key_pool,
    resolve_fmp_api_key,
)

__all__ = [
    "CredentialGroupResult",
    "CredentialSnapshot",
    "CredentialSource",
    "DEFAULT_MAX_BATCH",
    "FirecrawlKeyPoolSnapshot",
    "MarketplaceCredentialSnapshot",
    "build_channel_gateway_runtime_credentials",
    "feishu_app_ready",
    "get_credential_group",
    "get_feishu_event_credentials",
    "get_marketplace_credentials",
    "google_oauth_ready",
    "marketplace_url_host",
    "resolve_credential_group",
    "resolve_feishu_app_credentials",
    "resolve_firecrawl_key_pool",
    "resolve_fmp_api_key",
]
