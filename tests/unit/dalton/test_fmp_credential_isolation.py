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


@pytest.mark.asyncio
async def test_fmp_rotation_while_awaiting_redis_quota_forwards_without_old_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rotating or clearing the key while quota_marker_reset awaits Redis must never send HTTP with the retired key."""
    key_old = "test-fmp-redis-wait-old-0001"
    key_new = "test-fmp-redis-wait-new-0002"
    fp_old = fmp_key_fingerprint(key_old)
    fp_new = fmp_key_fingerprint(key_new)

    quota_started = asyncio.Event()
    quota_release = asyncio.Event()

    class _BlockingQuotaRedis(_InMemoryQuotaRedis):
        async def get(self, key: str) -> Any:
            if key == f"fmp:quota_exhausted:{fp_old}":
                quota_started.set()
                await quota_release.wait()
            return self.store.get(key)

    orig_quota_store = fmp_mod._quota_store
    redis_double = _BlockingQuotaRedis()
    monkeypatch.setattr(
        fmp_mod,
        "_quota_store",
        create_autospec(orig_quota_store, return_value=redis_double),
    )

    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(1, {"FMP_API_KEY": key_old}))
    old_client = await fmp_pkg.get_fmp_client()
    old_http = create_autospec(httpx.AsyncClient, instance=True)
    old_http.is_closed = False
    old_client._client = old_http

    # Start request on old_client; it pauses inside Redis quota lookup.
    req_task = asyncio.create_task(old_client._make_request("quote", {"symbol": "AAPL"}))
    await quota_started.wait()

    # Rotate key_old -> key_new while Redis lookup is suspended.
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(2, {"FMP_API_KEY": key_new}))
    await fmp_pkg.replace_fmp_client()
    assert old_client._retired is True

    new_client = await fmp_pkg.get_fmp_client()
    assert new_client._key_fp == fp_new
    new_http = create_autospec(httpx.AsyncClient, instance=True)
    new_http.is_closed = False
    new_http.get.return_value = httpx.Response(
        200,
        json=[{"symbol": "AAPL", "price": 212.0}],
        request=httpx.Request("GET", "https://financialmodelingprep.com/stable/quote"),
    )
    new_client._client = new_http

    # Resume Redis lookup: old_client must detect retirement and forward to new_client without touching old_http.
    quota_release.set()
    result = await req_task
    assert result == [{"symbol": "AAPL", "price": 212.0}]
    old_http.get.assert_not_awaited()
    new_http.get.assert_awaited_once()

    # Clear key during Redis wait -> fails cleanly with FMPRequestError(503) and zero HTTP calls.
    quota_started_2 = asyncio.Event()
    quota_release_2 = asyncio.Event()

    class _BlockingQuotaRedis2(_InMemoryQuotaRedis):
        async def get(self, key: str) -> Any:
            if key == f"fmp:quota_exhausted:{fp_new}":
                quota_started_2.set()
                await quota_release_2.wait()
            return self.store.get(key)

    monkeypatch.setattr(
        fmp_mod,
        "_quota_store",
        create_autospec(orig_quota_store, return_value=_BlockingQuotaRedis2()),
    )
    new_http.get.reset_mock()
    clear_task = asyncio.create_task(new_client._make_request("quote", {"symbol": "MSFT"}))
    await quota_started_2.wait()
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(3, {}))
    await fmp_pkg.replace_fmp_client()
    quota_release_2.set()

    with pytest.raises(FMPRequestError) as exc_info:
        await clear_task
    assert exc_info.value.status_code == 503
    new_http.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_market_data_provider_preflight_and_send_share_client_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MarketDataProvider preflight quota check and FMPDataSource send use the exact same client fingerprint."""
    from src.data_client.fmp.data_source import FMPDataSource
    from src.data_client.market_data_provider import MarketDataProvider, ProviderEntry

    key_1 = "test-fmp-provider-key-0001"
    key_2 = "test-fmp-provider-key-0002"
    fp_1 = fmp_key_fingerprint(key_1)
    fp_2 = fmp_key_fingerprint(key_2)

    checked_fps: list[str | None] = []
    sent_fps: list[str] = []

    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(1, {"FMP_API_KEY": key_1}))
    first_client = await fmp_pkg.get_fmp_client()

    orig_quota_reset = fmp_mod.quota_marker_reset

    async def _quota_with_mid_rotation(key_fp: str | None = None) -> datetime | None:
        checked_fps.append(key_fp)
        if key_fp == fp_1:
            # Rotate key while preflight is waiting on Redis!
            dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(2, {"FMP_API_KEY": key_2}))
            await fmp_pkg.replace_fmp_client()
            # Pre-install mock HTTP on the newly minted client for key_2
            active = await fmp_pkg.get_fmp_client()

            async def _record_get(*args: Any, **kwargs: Any) -> httpx.Response:
                _ = args
                headers = kwargs.get("headers") or {}
                sent_fps.append(fmp_key_fingerprint(headers["apikey"]))
                return httpx.Response(
                    200,
                    json=[{"date": "2026-10-23", "open": 100.0, "high": 102.0, "low": 99.0, "close": 101.0, "volume": 10}],
                    request=httpx.Request("GET", "https://financialmodelingprep.com/stable/historical-price-eod/full"),
                )

            mock_http = create_autospec(httpx.AsyncClient, instance=True)
            mock_http.is_closed = False
            mock_http.get.side_effect = _record_get
            active._client = mock_http
        return None

    monkeypatch.setattr(
        fmp_mod,
        "quota_marker_reset",
        create_autospec(orig_quota_reset, side_effect=_quota_with_mid_rotation),
    )

    old_http = create_autospec(httpx.AsyncClient, instance=True)
    old_http.is_closed = False
    first_client._client = old_http

    provider = MarketDataProvider([ProviderEntry("fmp", FMPDataSource(), {"all"})])
    bars, source, _ = await provider.get_daily_with_source("AAPL")
    assert source == "fmp"
    assert len(bars) == 1
    assert old_http.get.await_count == 0
    # After key_1 retired during preflight, preflight re-checked fp_2 and actual HTTP sent fp_2.
    assert checked_fps == [fp_1, fp_2, fp_2]
    assert sent_fps == [fp_2]


@pytest.mark.asyncio
async def test_index_prior_closes_cache_is_bucketed_by_client_fp_and_late_old_write_does_not_pollute_new_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow old-key _daily_closes finishing after key rotation writes only to its own fp bucket (or skips when retired)."""
    from datetime import date

    from src.data_client.fmp import data_source as ds_mod

    redis_double = _InMemoryQuotaRedis()
    monkeypatch.setattr(
        ds_mod,
        "get_cache_client",
        create_autospec(ds_mod.get_cache_client, return_value=redis_double),
    )

    key_old = "test-fmp-index-old-0001"
    key_new = "test-fmp-index-new-0002"
    fp_old = fmp_key_fingerprint(key_old)
    fp_new = fmp_key_fingerprint(key_new)

    old_client = FMPClient(api_key=key_old)
    new_client = FMPClient(api_key=key_new)

    old_started = asyncio.Event()
    old_release = asyncio.Event()

    async def _slow_old_eod(symbol: str, from_date: str, to_date: str) -> list[dict[str, Any]]:
        _ = (symbol, from_date, to_date)
        old_started.set()
        await old_release.wait()
        return [{"date": "2026-11-19", "price": 11111.0}]

    async def _fast_new_eod(symbol: str, from_date: str, to_date: str) -> list[dict[str, Any]]:
        _ = (symbol, from_date, to_date)
        return [{"date": "2026-11-19", "price": 22222.0}]

    old_client.get_eod_closes = create_autospec(old_client.get_eod_closes, side_effect=_slow_old_eod)  # type: ignore[method-assign]
    new_client.get_eod_closes = create_autospec(new_client.get_eod_closes, side_effect=_fast_new_eod)  # type: ignore[method-assign]

    session = date(2026, 11, 20)
    # 1. Start old request before rotation
    old_task = asyncio.create_task(ds_mod._daily_closes(old_client, "^TWII", session))
    await old_started.wait()

    # 2. Rotation completes; even if old_client was a per-request instance (not marked _retired)
    #    and finishes AFTER rotation, its cache write lands strictly in fp_old's bucket.
    old_release.set()
    old_closes = await old_task
    assert old_closes == {date(2026, 11, 19): 11111.0}
    assert f"fmp:prior_closes:{fp_old}:^TWII:2026-11-20" in redis_double.store
    assert f"fmp:prior_closes:{fp_new}:^TWII:2026-11-20" not in redis_double.store

    # 3. New client does NOT read old key's cached closes; fetches fresh data into fp_new's bucket
    new_closes = await ds_mod._daily_closes(new_client, "^TWII", session)
    assert new_closes == {date(2026, 11, 19): 22222.0}
    assert redis_double.store[f"fmp:prior_closes:{fp_new}:^TWII:2026-11-20"] == {
        "2026-11-19": 22222.0
    }
    assert new_client.get_eod_closes.await_count == 1

    # 4. If a retired client finishes in-flight, it skips cache write-back altogether
    retired_client = FMPClient(api_key="test-fmp-index-retired-0003")
    fp_ret = retired_client._key_fp

    async def _retiring_eod(symbol: str, from_date: str, to_date: str) -> list[dict[str, Any]]:
        _ = (symbol, from_date, to_date)
        retired_client._retired = True
        return [{"date": "2026-11-19", "price": 33333.0}]

    retired_client.get_eod_closes = create_autospec(retired_client.get_eod_closes, side_effect=_retiring_eod)  # type: ignore[method-assign]
    await ds_mod._daily_closes(retired_client, "^TWII", session)
    assert f"fmp:prior_closes:{fp_ret}:^TWII:2026-11-20" not in redis_double.store
