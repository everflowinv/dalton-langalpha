"""Unit tests for FMP key-fingerprint cache/quota isolation and retirement (§2.4.1)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest

from src.dalton.deployment_credentials import catalog as dc_catalog
from src.dalton.deployment_credentials import snapshot as dc_snapshot
from src.data_client import fmp as fmp_pkg
from src.data_client.fmp import fmp_client as fmp_mod
from src.data_client.fmp.fmp_client import (
    FMPClient,
    FMPRequestError,
    FmpQuotaExhausted,
    fmp_key_fingerprint,
    quota_marker_reset,
)
from src.server.services.setup_settings import environment as setup_env


class _InMemoryQuotaRedis:
    """Minimal Redis double matching the get/set methods used by fmp_client._quota_store()."""

    def __init__(self) -> None:
        self.store: dict[str, Any] = {}

    async def get(self, key: str) -> Any:
        return self.store.get(key)

    async def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        _ = ttl
        self.store[key] = value


@pytest.fixture(autouse=True)
def _reset_fmp_and_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FMP_API_KEY", raising=False)
    monkeypatch.setattr(setup_env, "_at_start", {})
    monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 2)
    dc_snapshot.reset_active_snapshot_for_test()
    fmp_pkg._fmp_client = None
    yield
    dc_snapshot.reset_active_snapshot_for_test()
    fmp_pkg._fmp_client = None


@pytest.mark.asyncio
async def test_fmp_quota_marker_and_parameterless_reset_are_isolated_by_key_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis_double = _InMemoryQuotaRedis()
    monkeypatch.setattr(fmp_mod, "_quota_store", lambda: redis_double)

    key_a = "test-fmp-key-alpha-0001"
    key_b = "test-fmp-key-beta-0002"
    fp_a = fmp_key_fingerprint(key_a)
    fp_b = fmp_key_fingerprint(key_b)
    assert fp_a != fp_b
    assert len(fp_a) == 12

    # 1. Activate key_a in snapshot and exhaust its quota via 429 response
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(1, {"FMP_API_KEY": key_a}))
    client_a = await fmp_pkg.get_fmp_client()
    assert client_a is not None
    assert client_a._key_fp == fp_a

    resp_429 = httpx.Response(
        429,
        json={"Error Message": "Limit Reach"},
        request=httpx.Request("GET", "https://financialmodelingprep.com/stable/quote"),
    )
    http_mock_a = create_autospec(httpx.AsyncClient, instance=True)
    http_mock_a.is_closed = False
    http_mock_a.get.return_value = resp_429
    client_a._client = http_mock_a

    with pytest.raises(FmpQuotaExhausted):
        await client_a._make_request("quote", {"symbol": "AAPL"})

    assert f"fmp:quota_exhausted:{fp_a}" in redis_double.store
    # Parameterless quota_marker_reset() (as called by market_data_provider.py:398) sees key_a's marker
    assert await quota_marker_reset() is not None
    assert await quota_marker_reset(fp_a) is not None
    assert await quota_marker_reset(fp_b) is None

    # 2. Rotate key_a -> key_b: old marker stays isolated under fp_a, new client starts clean
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(2, {"FMP_API_KEY": key_b}))
    await fmp_pkg.replace_fmp_client()

    client_b = await fmp_pkg.get_fmp_client()
    assert client_b is not None
    assert client_b is not client_a
    assert client_b._key_fp == fp_b

    # Parameterless quota_marker_reset() immediately returns None for key_b
    assert await quota_marker_reset() is None

    resp_200 = httpx.Response(
        200,
        json=[{"symbol": "AAPL", "price": 195.5}],
        request=httpx.Request("GET", "https://financialmodelingprep.com/stable/quote"),
    )
    http_mock_b = create_autospec(httpx.AsyncClient, instance=True)
    http_mock_b.is_closed = False
    http_mock_b.get.return_value = resp_200
    client_b._client = http_mock_b

    data = await client_b._make_request("quote", {"symbol": "AAPL"})
    assert data == [{"symbol": "AAPL", "price": 195.5}]


@pytest.mark.asyncio
async def test_fmp_retire_clears_cache_skips_inflight_writeback_and_forwards_or_rejects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis_double = _InMemoryQuotaRedis()
    monkeypatch.setattr(fmp_mod, "_quota_store", lambda: redis_double)

    key_old = "test-fmp-key-old-0003"
    key_new = "test-fmp-key-new-0004"

    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(1, {"FMP_API_KEY": key_old}))
    old_client = await fmp_pkg.get_fmp_client()
    assert old_client is not None

    # Seed in-memory response cache with a fingerprint-scoped entry
    old_client._cache[(old_client._key_fp, "quote", (("symbol", "AAPL"),))] = (
        datetime.now(timezone.utc) + timedelta(minutes=5),
        [{"symbol": "AAPL", "price": 100.0}],
    )
    assert len(old_client._cache) == 1

    # Start an in-flight request that pauses while retire() runs
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_get(*args: Any, **kwargs: Any) -> httpx.Response:
        _ = (args, kwargs)
        started.set()
        await release.wait()
        return httpx.Response(
            200,
            json=[{"symbol": "MSFT", "price": 410.0}],
            request=httpx.Request("GET", "https://financialmodelingprep.com/stable/quote"),
        )

    old_http = create_autospec(httpx.AsyncClient, instance=True)
    old_http.is_closed = False
    old_http.get.side_effect = _slow_get
    old_client._client = old_http

    inflight = asyncio.create_task(
        old_client._make_request("quote", {"symbol": "MSFT"}, use_cache=True)
    )
    await started.wait()

    # Rotate to key_new -> triggers retire() on old_client
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(2, {"FMP_API_KEY": key_new}))
    await fmp_pkg.replace_fmp_client()

    # Cache cleared immediately on retire()
    assert old_client._retired is True
    assert old_client._cache == {}

    # Release the in-flight request: it finishes cleanly but MUST NOT repopulate old_client._cache
    release.set()
    inflight_result = await inflight
    assert inflight_result == [{"symbol": "MSFT", "price": 410.0}]
    assert old_client._cache == {}

    # A caller still holding old_client forwards new requests to the active client (key_new)
    new_client = await fmp_pkg.get_fmp_client()
    assert new_client is not None
    new_http = create_autospec(httpx.AsyncClient, instance=True)
    new_http.is_closed = False
    new_http.get.return_value = httpx.Response(
        200,
        json=[{"symbol": "NVDA", "price": 135.0}],
        request=httpx.Request("GET", "https://financialmodelingprep.com/stable/quote"),
    )
    new_client._client = new_http

    forwarded_res = await old_client._make_request("quote", {"symbol": "NVDA"})
    assert forwarded_res == [{"symbol": "NVDA", "price": 135.0}]
    new_http.get.assert_awaited_once()

    # Clear FMP key completely -> held reference raises FMPRequestError without calling HTTP
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(3, {}))
    await fmp_pkg.replace_fmp_client()

    with pytest.raises(FMPRequestError):
        await old_client._make_request("quote", {"symbol": "NVDA"})


@pytest.mark.asyncio
async def test_fmp_cache_keys_include_key_fingerprint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fmp_mod, "_quota_store", lambda: _InMemoryQuotaRedis())
    c1 = FMPClient(api_key="test-fmp-key-one-0005")
    c2 = FMPClient(api_key="test-fmp-key-two-0006")
    assert c1._key_fp != c2._key_fp

    for client in (c1, c2):
        mock_http = create_autospec(httpx.AsyncClient, instance=True)
        mock_http.is_closed = False
        mock_http.get.return_value = httpx.Response(
            200,
            json=[{"symbol": "AAPL", "price": 195.0}],
            request=httpx.Request("GET", "https://financialmodelingprep.com/stable/quote"),
        )
        client._client = mock_http
        await client._make_request("quote", {"symbol": "AAPL"}, use_cache=True)

    k1 = next(iter(c1._cache.keys()))
    k2 = next(iter(c2._cache.keys()))
    assert isinstance(k1, str) and k1.startswith(f"{c1._key_fp}:")
    assert isinstance(k2, str) and k2.startswith(f"{c2._key_fp}:")
    assert k1 != k2
