"""
FMP (Financial Modeling Prep) data source module.
"""

from typing import Optional
import asyncio
from contextlib import asynccontextmanager

# DALTON-HOOK(deployment-credentials): export FMP fingerprint, key resolution, and managed client retirement helpers
from .fmp_client import (
    FMPClient,
    FMPRequestError,
    drain_managed_fmp_clients,
    fmp_key_fingerprint,
    quota_marker_reset,
    resolve_fmp_api_key,
    trip_quota_marker,
)

__all__ = [
    "FMPClient",
    "FMPRequestError",
    "fmp_key_fingerprint",
    "quota_marker_reset",
    "resolve_fmp_api_key",
    "trip_quota_marker",
    "get_fmp_client",
    "close_fmp_client",
    "fmp_lifespan",
    "replace_fmp_client",
]

# Async singleton for FMPClient
_fmp_client: Optional[FMPClient] = None
_client_lock = asyncio.Lock()


async def get_fmp_client() -> FMPClient:
    """
    Get or create a singleton FMPClient instance (async-safe).

    Uses asyncio.Lock to ensure thread-safe initialization in async context.
    The client is lazily initialized on first use.

    Returns:
        FMPClient: The singleton FMP client instance
    """
    global _fmp_client
    stale: Optional[FMPClient] = None
    # DALTON-HOOK(deployment-credentials): retire stale singleton automatically when active FMP key rotates or clears
    async with _client_lock:
        if _fmp_client is not None and not _fmp_client._is_active_credential_current():
            stale, _fmp_client = _fmp_client, None
        try:
            if _fmp_client is None:
                _fmp_client = FMPClient()
            active = _fmp_client
        except Exception:
            if stale is not None:
                await stale.retire()
            raise
    if stale is not None:
        await stale.retire()
    return active


async def close_fmp_client() -> None:
    """
    Close the singleton FMPClient (call on shutdown).

    Should be called during application shutdown to properly close
    the HTTP client and release resources.
    """
    global _fmp_client
    async with _client_lock:
        if _fmp_client is not None:
            await _fmp_client.close()
            _fmp_client = None


async def replace_fmp_client() -> None:
    """For a changed key: the next caller gets a client built with the new one,
    and every live managed client closes once the requests running on it finish."""
    global _fmp_client
    # DALTON-HOOK(deployment-credentials): retire both the shared singleton and all tracked deployment-key FMP clients
    async with _client_lock:
        old, _fmp_client = _fmp_client, None
        managed = drain_managed_fmp_clients()
    to_retire: list[FMPClient] = []
    seen_ids: set[int] = set()
    for candidate in ([old] if old is not None else []) + managed:
        if id(candidate) not in seen_ids:
            seen_ids.add(id(candidate))
            to_retire.append(candidate)
    for client in to_retire:
        await client.retire()


@asynccontextmanager
async def fmp_lifespan(app):
    """FastMCP lifespan that closes the shared FMPClient on shutdown."""
    yield
    await close_fmp_client()
