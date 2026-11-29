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
    monkeypatch.setattr(
        fmp_mod,
        "_quota_store",
        create_autospec(fmp_mod._quota_store, return_value=redis_double),
    )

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
    monkeypatch.setattr(
        fmp_mod,
        "_quota_store",
        create_autospec(fmp_mod._quota_store, return_value=redis_double),
    )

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
    monkeypatch.setattr(
        fmp_mod,
        "_quota_store",
        create_autospec(fmp_mod._quota_store, side_effect=_InMemoryQuotaRedis),
    )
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


@pytest.mark.asyncio
async def test_fmp_double_consecutive_rotation_during_quota_waits_uses_third_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two consecutive key rotations across two Redis quota waits (even when the intermediate
    key's quota marker is tripped) must ignore retired quota results and dispatch on the 3rd client."""
    from src.data_client.fmp.data_source import FMPDataSource
    from src.data_client.market_data_provider import MarketDataProvider, ProviderEntry

    key_1 = "test-fmp-double-rot-0001"
    key_2 = "test-fmp-double-rot-0002"
    key_3 = "test-fmp-double-rot-0003"
    fp_1 = fmp_key_fingerprint(key_1)
    fp_2 = fmp_key_fingerprint(key_2)
    fp_3 = fmp_key_fingerprint(key_3)

    checked_fps: list[str | None] = []
    sent_fps: list[str] = []

    def _attach_http(client: FMPClient, price: float) -> Any:
        async def _get(*args: Any, **kwargs: Any) -> httpx.Response:
            _ = args
            headers = kwargs.get("headers") or {}
            sent_fps.append(fmp_key_fingerprint(headers["apikey"]))
            return httpx.Response(
                200,
                json=[{"date": "2026-10-23", "open": price, "high": price, "low": price, "close": price, "volume": 1}],
                request=httpx.Request("GET", "https://financialmodelingprep.com/stable/historical-price-eod/full"),
            )

        mock_http = create_autospec(httpx.AsyncClient, instance=True)
        mock_http.is_closed = False
        mock_http.get.side_effect = _get
        client._client = mock_http
        return mock_http

    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(1, {"FMP_API_KEY": key_1}))
    c1 = await fmp_pkg.get_fmp_client()
    http_1 = _attach_http(c1, 100.0)
    http_2_holder: list[Any] = []

    orig_quota_reset = fmp_mod.quota_marker_reset

    async def _double_rotate_quota(key_fp: str | None = None) -> datetime | None:
        checked_fps.append(key_fp)
        if key_fp == fp_1:
            dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(2, {"FMP_API_KEY": key_2}))
            await fmp_pkg.replace_fmp_client()
            c2 = await fmp_pkg.get_fmp_client()
            http_2_holder.append(_attach_http(c2, 200.0))
            return None
        if key_fp == fp_2:
            # Second rotation while awaiting the second quota lookup, AND fp_2 returns a tripped marker!
            dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(3, {"FMP_API_KEY": key_3}))
            await fmp_pkg.replace_fmp_client()
            c3 = await fmp_pkg.get_fmp_client()
            _attach_http(c3, 300.0)
            return datetime.now(timezone.utc) + timedelta(hours=2)
        return None

    monkeypatch.setattr(
        fmp_mod,
        "quota_marker_reset",
        create_autospec(orig_quota_reset, side_effect=_double_rotate_quota),
    )

    provider = MarketDataProvider([ProviderEntry("fmp", FMPDataSource(), {"all"})])
    bars, source, _ = await provider.get_daily_with_source("AAPL")
    assert source == "fmp"
    assert bars[0]["close"] == 300.0
    assert http_1.get.await_count == 0
    assert http_2_holder and http_2_holder[0].get.await_count == 0
    # Preflight checked fp_1 -> rotated -> fp_2 (tripped, but retired!) -> rotated -> fp_3; send checked fp_3 and sent key_3
    assert checked_fps == [fp_1, fp_2, fp_3, fp_3]
    assert sent_fps == [fp_3]


@pytest.mark.asyncio
async def test_fmp_rotation_after_preflight_before_send_rechecks_new_client_quota(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the key rotates AFTER MarketDataProvider preflight passes and BEFORE actual HTTP send,
    FMPClient re-checks quota on the replacement client (never sending across fingerprints)."""
    from src.data_client.fmp.data_source import FMPDataSource
    from src.data_client.market_data_provider import MarketDataProvider, ProviderEntry

    key_1 = "test-fmp-post-preflight-0001"
    key_2 = "test-fmp-post-preflight-0002"
    fp_1 = fmp_key_fingerprint(key_1)
    fp_2 = fmp_key_fingerprint(key_2)

    checked_fps: list[str | None] = []
    sent_fps: list[str] = []
    fp2_tripped = False

    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(1, {"FMP_API_KEY": key_1}))
    c1 = await fmp_pkg.get_fmp_client()
    http_1 = create_autospec(httpx.AsyncClient, instance=True)
    http_1.is_closed = False
    c1._client = http_1

    orig_get_client_1 = c1._get_client

    async def _rotate_right_before_send() -> httpx.AsyncClient:
        # Simulate key rotation right before HTTP send (after both preflight and c1's quota lookup passed)
        dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(2, {"FMP_API_KEY": key_2}))
        await fmp_pkg.replace_fmp_client()
        c2 = await fmp_pkg.get_fmp_client()

        async def _get_2(*args: Any, **kwargs: Any) -> httpx.Response:
            _ = args
            sent_fps.append(fmp_key_fingerprint((kwargs.get("headers") or {})["apikey"]))
            return httpx.Response(
                200,
                json=[{"date": "2026-10-23", "open": 250.0, "high": 255.0, "low": 249.0, "close": 252.0, "volume": 5}],
                request=httpx.Request("GET", "https://financialmodelingprep.com/stable/historical-price-eod/full"),
            )

        http_2 = create_autospec(httpx.AsyncClient, instance=True)
        http_2.is_closed = False
        http_2.get.side_effect = _get_2
        c2._client = http_2
        return await orig_get_client_1()

    c1._get_client = create_autospec(orig_get_client_1, side_effect=_rotate_right_before_send)  # type: ignore[method-assign]

    orig_quota_reset = fmp_mod.quota_marker_reset

    async def _quota(key_fp: str | None = None) -> datetime | None:
        checked_fps.append(key_fp)
        if fp2_tripped and key_fp == fp_2:
            return datetime.now(timezone.utc) + timedelta(hours=3)
        return None

    monkeypatch.setattr(
        fmp_mod,
        "quota_marker_reset",
        create_autospec(orig_quota_reset, side_effect=_quota),
    )

    # Case A: replacement key_2 has quota -> re-checks fp_2 and sends with key_2 only
    provider = MarketDataProvider([ProviderEntry("fmp", FMPDataSource(), {"all"})])
    bars, source, _ = await provider.get_daily_with_source("MSFT")
    assert source == "fmp"
    assert bars[0]["close"] == 252.0
    assert http_1.get.await_count == 0
    assert checked_fps == [fp_1, fp_1, fp_2]
    assert sent_fps == [fp_2]

    # Case B: replacement key_2's quota IS tripped -> zero HTTP sent on either key, falls back to next source!
    fmp_pkg._fmp_client = None
    checked_fps.clear()
    sent_fps.clear()
    fp2_tripped = True

    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(10, {"FMP_API_KEY": key_1}))
    c1b = await fmp_pkg.get_fmp_client()
    http_1b = create_autospec(httpx.AsyncClient, instance=True)
    http_1b.is_closed = False
    c1b._client = http_1b
    orig_get_client_1b = c1b._get_client

    async def _rotate_to_exhausted() -> httpx.AsyncClient:
        dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(11, {"FMP_API_KEY": key_2}))
        await fmp_pkg.replace_fmp_client()
        c2b = await fmp_pkg.get_fmp_client()
        http_2b = create_autospec(httpx.AsyncClient, instance=True)
        http_2b.is_closed = False
        c2b._client = http_2b
        return await orig_get_client_1b()

    c1b._get_client = create_autospec(orig_get_client_1b, side_effect=_rotate_to_exhausted)  # type: ignore[method-assign]

    class _FallbackSource:
        async def get_daily(self, symbol: str, **kwargs: Any) -> list[dict[str, Any]]:
            _ = (symbol, kwargs)
            return [{"time": 1, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 1}]

    provider_fb = MarketDataProvider(
        [
            ProviderEntry("fmp", FMPDataSource(), {"all"}),
            ProviderEntry("yfinance", _FallbackSource(), {"all"}),
        ]
    )
    bars_fb, source_fb, _ = await provider_fb.get_daily_with_source("MSFT")
    assert source_fb == "yfinance"
    assert bars_fb[0]["close"] == 10.0
    assert http_1b.get.await_count == 0
    assert sent_fps == []
    assert checked_fps == [fp_1, fp_1, fp_2]


@pytest.mark.asyncio
async def test_earnings_calendar_redis_cache_bucketed_skips_on_clear_and_ignores_late_old_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Earnings calendar Redis cache is bucketed by FMP key fp, skipped when cleared, and drops late writes after rotation."""
    from src.dalton.market_data import calendar_fallback as cf
    from src.server.app import calendar as cal_app
    from src.server.services.cache import earnings_cache_service as ecs_mod

    redis_double = _InMemoryQuotaRedis()
    monkeypatch.setattr(
        ecs_mod,
        "get_cache_client",
        create_autospec(ecs_mod.get_cache_client, return_value=redis_double),
    )
    monkeypatch.setattr(
        cf,
        "cached_yf_earnings",
        create_autospec(cf.cached_yf_earnings, return_value=None),
    )
    yf_store = create_autospec(cf.store_yf_earnings, return_value=None)
    monkeypatch.setattr(cf, "store_yf_earnings", yf_store)
    yf_rows = [{"symbol": "YFCO", "date": "2026-11-02"}]
    yf_fetch = create_autospec(cf.earnings_from_yfinance, return_value=yf_rows)
    monkeypatch.setattr(cf, "earnings_from_yfinance", yf_fetch)

    key_a = "test-fmp-cal-key-aaaa"
    key_b = "test-fmp-cal-key-bbbb"
    fp_a = fmp_key_fingerprint(key_a)
    fp_b = fmp_key_fingerprint(key_b)

    fmp_rows_a = [{"symbol": "FMP_A", "date": "2026-11-02"}]
    fmp_rows_b = [{"symbol": "FMP_B", "date": "2026-11-02"}]

    def _make_fake_get_fmp(rows_by_fp: dict[str, list[dict[str, Any]]]):
        orig_cls = fmp_mod.FMPClient

        async def _getter() -> Any:
            active = fmp_mod.resolve_fmp_api_key()
            if not active:
                raise ValueError("FMP API key required")
            fp = fmp_key_fingerprint(active)
            inst = create_autospec(orig_cls, instance=True)
            inst._key_fp = fp
            inst._retired = False
            inst.get_earnings_calendar_by_date.return_value = rows_by_fp[fp]
            return inst

        return create_autospec(fmp_pkg.get_fmp_client, side_effect=_getter)

    monkeypatch.setattr(
        cal_app,
        "get_fmp_client",
        _make_fake_get_fmp({fp_a: fmp_rows_a, fp_b: fmp_rows_b}),
    )

    # 1. Key A populates earnings:v3:{fp_a}:...
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(1, {"FMP_API_KEY": key_a}))
    res_a = await cal_app.get_earnings_calendar(user_id="u1", from_date="2026-11-01", to_date="2026-11-07")
    assert [e.symbol for e in res_a.data] == ["FMP_A"]
    assert f"earnings:v3:{fp_a}:2026-11-01:2026-11-07" in redis_double.store
    assert "earnings:v2:2026-11-01:2026-11-07" not in redis_double.store

    # 2. Rotate to Key B -> misses Key A's cache and populates earnings:v3:{fp_b}:...
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(2, {"FMP_API_KEY": key_b}))
    res_b = await cal_app.get_earnings_calendar(user_id="u1", from_date="2026-11-01", to_date="2026-11-07")
    assert [e.symbol for e in res_b.data] == ["FMP_B"]
    assert f"earnings:v3:{fp_b}:2026-11-01:2026-11-07" in redis_double.store

    # 3. Clear FMP key -> skips FMP 24h cache completely and falls back to yfinance!
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(3, {}))
    res_clear = await cal_app.get_earnings_calendar(user_id="u1", from_date="2026-11-01", to_date="2026-11-07")
    assert [e.symbol for e in res_clear.data] == ["YFCO"]
    yf_fetch.assert_awaited_once_with("2026-11-01", "2026-11-07")

    # 4. Old request completing AFTER key rotation must NOT write back to shared or new bucket
    redis_double.store.clear()
    started = asyncio.Event()
    release = asyncio.Event()
    orig_cls = fmp_mod.FMPClient

    async def _slow_getter() -> Any:
        active = fmp_mod.resolve_fmp_api_key()
        inst = create_autospec(orig_cls, instance=True)
        inst._key_fp = fmp_key_fingerprint(active)
        inst._retired = False

        async def _slow_fetch(**kw: Any) -> list[dict[str, Any]]:
            _ = kw
            started.set()
            await release.wait()
            return [{"symbol": "STALE_A", "date": "2026-11-02"}]

        inst.get_earnings_calendar_by_date.side_effect = _slow_fetch
        return inst

    monkeypatch.setattr(
        cal_app,
        "get_fmp_client",
        create_autospec(fmp_pkg.get_fmp_client, side_effect=_slow_getter),
    )
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(4, {"FMP_API_KEY": key_a}))
    old_task = asyncio.create_task(
        cal_app.get_earnings_calendar(user_id="u1", from_date="2026-11-01", to_date="2026-11-07")
    )
    await started.wait()
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(5, {"FMP_API_KEY": key_b}))
    release.set()
    await old_task
    assert redis_double.store == {}


@pytest.mark.asyncio
async def test_analyst_data_redis_cache_bucketed_skips_on_clear_and_ignores_late_old_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Analyst ratings Redis cache is bucketed by FMP key fp, skipped when cleared, and drops late writes after rotation."""
    from src import data_client as dc_pkg
    from src.data_client.base import FinancialDataSource
    from src.data_client.financial_data_provider import FinancialDataProvider
    from src.server.app import market_data as md_app
    from src.utils.cache import redis_cache as rc_mod

    redis_double = _InMemoryQuotaRedis()
    monkeypatch.setattr(
        rc_mod,
        "get_cache_client",
        create_autospec(rc_mod.get_cache_client, return_value=redis_double),
    )

    provider = create_autospec(FinancialDataProvider, instance=True)
    provider.financial = create_autospec(FinancialDataSource, instance=True)
    provider.financial.get_analyst_price_targets.return_value = [
        {"targetHigh": 300.0, "targetLow": 200.0, "targetConsensus": 250.0, "targetMedian": 255.0}
    ]
    monkeypatch.setattr(
        dc_pkg,
        "get_financial_data_provider",
        create_autospec(dc_pkg.get_financial_data_provider, return_value=provider),
    )

    key_a = "test-fmp-analyst-key-aaaa"
    key_b = "test-fmp-analyst-key-bbbb"
    fp_a = fmp_key_fingerprint(key_a)
    fp_b = fmp_key_fingerprint(key_b)

    grades_by_fp = {
        fp_a: [{"date": "2026-11-01", "gradingCompany": "FirmA", "newGrade": "Buy"}],
        fp_b: [{"date": "2026-11-02", "gradingCompany": "FirmB", "newGrade": "Hold"}],
    }
    orig_fmp_cls = fmp_mod.FMPClient
    orig_get_fmp = fmp_pkg.get_fmp_client

    async def _get_fmp() -> Any:
        active = fmp_mod.resolve_fmp_api_key()
        if not active:
            raise ValueError("FMP API key required")
        fp = fmp_key_fingerprint(active)
        inst = create_autospec(orig_fmp_cls, instance=True)
        inst._key_fp = fp
        inst._retired = False
        inst.get_stock_grades.return_value = grades_by_fp[fp]
        return inst

    monkeypatch.setattr(fmp_pkg, "get_fmp_client", create_autospec(orig_get_fmp, side_effect=_get_fmp))

    # 1. Key A caches under analyst:v2:{fp_a}:NVDA (no shared analyst:NVDA key)
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(1, {"FMP_API_KEY": key_a}))
    resp_a = await md_app.get_analyst_data("NVDA", user_id="u1", grade_limit=10)
    assert [g.company for g in resp_a.grades] == ["FirmA"]
    assert f"analyst:v2:{fp_a}:NVDA" in redis_double.store
    assert "analyst:NVDA" not in redis_double.store

    # 2. Rotate to Key B -> misses Key A cache, fetches FirmB into fp_b bucket
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(2, {"FMP_API_KEY": key_b}))
    resp_b = await md_app.get_analyst_data("NVDA", user_id="u1", grade_limit=10)
    assert [g.company for g in resp_b.grades] == ["FirmB"]
    assert f"analyst:v2:{fp_b}:NVDA" in redis_double.store

    # 3. Clear FMP key -> skips FMP cache, falls back to yfinance price targets + empty grades note
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(3, {}))
    resp_clear = await md_app.get_analyst_data("NVDA", user_id="u1", grade_limit=10)
    assert resp_clear.grades == []
    assert resp_clear.priceTargets is not None and resp_clear.priceTargets.targetConsensus == 250.0
    assert resp_clear.gradesNote is not None and "FMP" in resp_clear.gradesNote
    assert "analyst:NVDA" not in redis_double.store

    # 4. Old request completing AFTER rotation does NOT write back
    redis_double.store.clear()
    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_get_fmp() -> Any:
        active = fmp_mod.resolve_fmp_api_key()
        inst = create_autospec(orig_fmp_cls, instance=True)
        inst._key_fp = fmp_key_fingerprint(active)
        inst._retired = False

        async def _slow_grades(*a: Any, **kw: Any) -> list[dict[str, Any]]:
            _ = (a, kw)
            started.set()
            await release.wait()
            return [{"date": "2026-11-01", "gradingCompany": "StaleFirm", "newGrade": "Buy"}]

        inst.get_stock_grades.side_effect = _slow_grades
        return inst

    monkeypatch.setattr(
        fmp_pkg,
        "get_fmp_client",
        create_autospec(orig_get_fmp, side_effect=_slow_get_fmp),
    )
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(4, {"FMP_API_KEY": key_a}))
    old_task = asyncio.create_task(md_app.get_analyst_data("NVDA", user_id="u1", grade_limit=10))
    await started.wait()
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(5, {"FMP_API_KEY": key_b}))
    release.set()
    await old_task
    assert redis_double.store == {}


@pytest.mark.asyncio
async def test_earnings_call_transcript_redis_cache_bucketed_skips_on_clear_and_ignores_late_old_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Earnings call transcript Redis cache is bucketed by FMP client fp, skipped when cleared, and drops late writes."""
    from datetime import date

    from src.data_client.fmp.fmp_client import CallDate
    from src.tools.sec import earnings_call as ec_mod
    from src.tools.sec.types import FilingType

    redis_double = _InMemoryQuotaRedis()
    monkeypatch.setattr(
        ec_mod,
        "get_cache_client",
        create_autospec(ec_mod.get_cache_client, return_value=redis_double),
    )

    key_a = "test-fmp-call-key-aaaa"
    key_b = "test-fmp-call-key-bbbb"
    fp_a = fmp_key_fingerprint(key_a)
    fp_b = fmp_key_fingerprint(key_b)
    call_dates = [CallDate(4, 2024, date(2024, 8, 6))]
    transcript_by_fp = {
        fp_a: [{"content": "Transcript from Key A"}],
        fp_b: [{"content": "Transcript from Key B"}],
    }
    orig_fmp_cls = ec_mod.FMPClient

    def _fmp_ctor(*args: Any, **kwargs: Any) -> Any:
        _ = (args, kwargs)
        active = fmp_mod.resolve_fmp_api_key()
        if not active:
            raise ValueError("FMP API key required")
        fp = fmp_key_fingerprint(active)
        inst = create_autospec(orig_fmp_cls, instance=True)
        inst._key_fp = fp
        inst._retired = False
        inst.__aenter__.return_value = inst
        inst.__aexit__.return_value = False
        inst.get_earnings_call_dates.return_value = call_dates
        inst.get_earnings_call_transcript.return_value = transcript_by_fp[fp]
        return inst

    monkeypatch.setattr(ec_mod, "FMPClient", create_autospec(orig_fmp_cls, side_effect=_fmp_ctor))

    # 1. Key A caches under sec:fmp:transcript:{fp_a}:...
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(1, {"FMP_API_KEY": key_a}))
    call_a = await ec_mod.fetch_matching_earnings_call("ACME", FilingType.FORM_10K, "2024-06-30")
    assert call_a is not None and call_a.transcript == "Transcript from Key A"
    assert f"sec:fmp:transcript:{fp_a}:ACME:2024:4:2024-08-06" in redis_double.store
    assert "sec:fmp:transcript:ACME:2024:4:2024-08-06" not in redis_double.store

    # 2. Rotate to Key B -> misses Key A cache, caches under fp_b
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(2, {"FMP_API_KEY": key_b}))
    call_b = await ec_mod.fetch_matching_earnings_call("ACME", FilingType.FORM_10K, "2024-06-30")
    assert call_b is not None and call_b.transcript == "Transcript from Key B"
    assert f"sec:fmp:transcript:{fp_b}:ACME:2024:4:2024-08-06" in redis_double.store

    # 3. Clear FMP key -> skips FMP cache and raises ValueError for caller's existing fallback path
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(3, {}))
    with pytest.raises(ValueError, match="FMP API key required"):
        await ec_mod.fetch_matching_earnings_call("ACME", FilingType.FORM_10K, "2024-06-30")

    # 4. Old request finishing AFTER key rotation must NOT write to shared key or new bucket
    redis_double.store.clear()
    started = asyncio.Event()
    release = asyncio.Event()

    def _slow_ctor(*args: Any, **kwargs: Any) -> Any:
        _ = (args, kwargs)
        active = fmp_mod.resolve_fmp_api_key()
        inst = create_autospec(orig_fmp_cls, instance=True)
        inst._key_fp = fmp_key_fingerprint(active)
        inst._retired = False
        inst.__aenter__.return_value = inst
        inst.__aexit__.return_value = False
        inst.get_earnings_call_dates.return_value = call_dates

        async def _slow_tx(*a: Any, **kw: Any) -> list[dict[str, Any]]:
            _ = (a, kw)
            started.set()
            await release.wait()
            return [{"content": "Late Transcript A"}]

        inst.get_earnings_call_transcript.side_effect = _slow_tx
        return inst

    monkeypatch.setattr(ec_mod, "FMPClient", create_autospec(orig_fmp_cls, side_effect=_slow_ctor))
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(4, {"FMP_API_KEY": key_a}))
    old_task = asyncio.create_task(
        ec_mod.fetch_matching_earnings_call("ACME", FilingType.FORM_10K, "2024-06-30")
    )
    await started.wait()
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(5, {"FMP_API_KEY": key_b}))
    release.set()
    await old_task
    assert redis_double.store == {}


@pytest.mark.asyncio
async def test_calendar_grades_and_earnings_call_recheck_quota_on_rotation_while_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Earnings calendar, analyst grades, and earnings call all re-check active credentials
    and re-run quota verification on the current client when the FMP key rotates during a
    quota wait (never sending HTTP on the retired key)."""
    from src import data_client as dc_pkg
    from src.dalton.market_data import calendar_fallback as cf
    from src.data_client.base import FinancialDataSource
    from src.data_client.financial_data_provider import FinancialDataProvider
    from src.server.app import calendar as cal_app
    from src.server.app import market_data as md_app
    from src.server.services.cache import earnings_cache_service as ecs_mod
    from src.tools.sec import earnings_call as ec_mod
    from src.tools.sec.types import FilingType
    from src.utils.cache import redis_cache as rc_mod

    key_a = "test-fmp-wait-rotate-key-aaaa"
    key_b = "test-fmp-wait-rotate-key-bbbb"
    fp_a = fmp_key_fingerprint(key_a)
    fp_b = fmp_key_fingerprint(key_b)

    redis_double = _InMemoryQuotaRedis()
    monkeypatch.setattr(
        ecs_mod,
        "get_cache_client",
        create_autospec(ecs_mod.get_cache_client, return_value=redis_double),
    )
    monkeypatch.setattr(
        rc_mod,
        "get_cache_client",
        create_autospec(rc_mod.get_cache_client, return_value=redis_double),
    )
    monkeypatch.setattr(
        ec_mod,
        "get_cache_client",
        create_autospec(ec_mod.get_cache_client, return_value=redis_double),
    )
    monkeypatch.setattr(
        cf,
        "cached_yf_earnings",
        create_autospec(cf.cached_yf_earnings, return_value=None),
    )
    monkeypatch.setattr(
        cf,
        "store_yf_earnings",
        create_autospec(cf.store_yf_earnings, return_value=None),
    )
    monkeypatch.setattr(
        cf,
        "earnings_from_yfinance",
        create_autospec(cf.earnings_from_yfinance, return_value=[]),
    )

    provider = create_autospec(FinancialDataProvider, instance=True)
    provider.financial = create_autospec(FinancialDataSource, instance=True)
    provider.financial.get_analyst_price_targets.return_value = [
        {"targetHigh": 200.0, "targetLow": 100.0, "targetConsensus": 150.0, "targetMedian": 150.0}
    ]
    monkeypatch.setattr(
        dc_pkg,
        "get_financial_data_provider",
        create_autospec(dc_pkg.get_financial_data_provider, return_value=provider),
    )

    sent_api_keys: list[str] = []
    quota_checked_fps: list[str] = []
    orig_async_client = httpx.AsyncClient

    def _mock_transport_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        _ = (args, kwargs)

        def _handler(req: httpx.Request) -> httpx.Response:
            sent_api_keys.append(req.headers.get("apikey", ""))
            path = req.url.path
            if "earnings-calendar" in path:
                return httpx.Response(200, json=[{"symbol": "ROT_CAL_B", "date": "2026-11-02"}])
            if "grades" in path:
                return httpx.Response(
                    200,
                    json=[{"date": "2026-11-02", "gradingCompany": "RotFirmB", "newGrade": "Buy"}],
                )
            if "earning-call-transcript-dates" in path:
                return httpx.Response(
                    200,
                    json=[{"quarter": 4, "fiscalYear": 2024, "date": "2024-08-06"}],
                )
            return httpx.Response(200, json=[{"content": "Transcript from Key B"}])

        return orig_async_client(transport=httpx.MockTransport(_handler))

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        create_autospec(orig_async_client, side_effect=_mock_transport_client),
    )

    # Rotate A -> B during the FIRST quota check for fp_a in each sub-case
    rev = 10

    async def _rotate_on_first_fp_a(key_fp: str | None = None) -> float | None:
        nonlocal rev
        quota_checked_fps.append(key_fp or "")
        if key_fp == fp_a:
            rev += 1
            dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(rev, {"FMP_API_KEY": key_b}))
            await fmp_pkg.replace_fmp_client()
        return None

    monkeypatch.setattr(
        fmp_mod,
        "quota_marker_reset",
        create_autospec(fmp_mod.quota_marker_reset, side_effect=_rotate_on_first_fp_a),
    )

    # Sub-case 1: Earnings calendar waits on quota(fp_a), rotates to key_b, re-checks quota(fp_b), sends with key_b
    await fmp_pkg.replace_fmp_client()
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(1, {"FMP_API_KEY": key_a}))
    cal_resp = await cal_app.get_earnings_calendar(user_id="u1", from_date="2026-11-01", to_date="2026-11-07")
    assert [e.symbol for e in cal_resp.data] == ["ROT_CAL_B"]
    assert quota_checked_fps == [fp_a, fp_b]
    assert sent_api_keys == [key_b]

    # Sub-case 2: Analyst grades waits on quota(fp_a), rotates to key_b, re-checks quota(fp_b), sends with key_b
    quota_checked_fps.clear()
    sent_api_keys.clear()
    redis_double.store.clear()
    await fmp_pkg.replace_fmp_client()
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(20, {"FMP_API_KEY": key_a}))
    md_resp = await md_app.get_analyst_data("NVDA", user_id="u1", grade_limit=5)
    assert [g.company for g in md_resp.grades] == ["RotFirmB"]
    assert quota_checked_fps == [fp_a, fp_b]
    assert sent_api_keys == [key_b]

    # Sub-case 3: Earnings call waits on quota(fp_a) during call-dates lookup, rotates to key_b,
    # re-checks quota(fp_b), and sends both calls with key_b (never key_a!)
    quota_checked_fps.clear()
    sent_api_keys.clear()
    redis_double.store.clear()
    await fmp_pkg.replace_fmp_client()
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(30, {"FMP_API_KEY": key_a}))
    ec_resp = await ec_mod.fetch_matching_earnings_call("ACME", FilingType.FORM_10K, "2024-06-30")
    assert ec_resp is not None and ec_resp.transcript == "Transcript from Key B"
    assert quota_checked_fps[0:2] == [fp_a, fp_b]
    assert sent_api_keys == [key_b, key_b]


@pytest.mark.asyncio
async def test_earnings_call_key_cleared_after_dates_blocks_transcript_http_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When FMP_API_KEY is cleared after get_earnings_call_dates returns and before the
    transcript request starts, no transcript HTTP request is sent and no stale cache is used."""
    from src.tools.sec import earnings_call as ec_mod
    from src.tools.sec.types import FilingType

    key_a = "test-fmp-clear-mid-call-aaaa"
    fp_a = fmp_key_fingerprint(key_a)
    redis_double = _InMemoryQuotaRedis()
    # Pre-seed bucket A to verify cleared key does not even serve cached bucket A
    redis_double.store[f"sec:fmp:transcript:{fp_a}:ACME:2024:4:2024-08-06"] = "Cached A"
    monkeypatch.setattr(
        ec_mod,
        "get_cache_client",
        create_autospec(ec_mod.get_cache_client, return_value=redis_double),
    )
    monkeypatch.setattr(
        fmp_mod,
        "quota_marker_reset",
        create_autospec(fmp_mod.quota_marker_reset, return_value=None),
    )

    sent_paths: list[str] = []
    orig_async_client = httpx.AsyncClient

    def _mock_transport_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        _ = (args, kwargs)

        def _handler(req: httpx.Request) -> httpx.Response:
            sent_paths.append(req.url.path)
            if "earning-call-transcript-dates" in req.url.path:
                # Simulate clearing the deployment FMP key right after call dates are fetched
                dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(2, {}))
                return httpx.Response(
                    200,
                    json=[{"quarter": 4, "fiscalYear": 2024, "date": "2024-08-06"}],
                )
            return httpx.Response(200, json=[{"content": "SHOULD_NEVER_BE_SENT"}])

        return orig_async_client(transport=httpx.MockTransport(_handler))

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        create_autospec(orig_async_client, side_effect=_mock_transport_client),
    )

    await fmp_pkg.replace_fmp_client()
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(1, {"FMP_API_KEY": key_a}))
    with pytest.raises(FMPRequestError) as exc_info:
        await ec_mod.fetch_matching_earnings_call("ACME", FilingType.FORM_10K, "2024-06-30")
    assert exc_info.value.status_code == 503
    # Only the dates request ran; transcript HTTP request was NEVER sent
    assert len(sent_paths) == 1
    assert "earning-call-transcript-dates" in sent_paths[0]


@pytest.mark.asyncio
async def test_analyst_data_merged_cache_rejects_cross_client_fmp_fallback_and_caches_same_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Analyst response tracks price-target and grades provenance separately:
    1) When grades came from client A, price targets fell back from yfinance to FMP client B,
       and the active key reverted to A before write-back, the cross-client merged result MUST NOT
       be cached under bucket A or B.
    2) When both FMP-backed price targets and grades came from the same still-active client A,
       the merged response IS cached under analyst:v2:{fp_a}:{symbol}."""
    from src import data_client as dc_pkg
    from src.dalton.market_data_fallback import FallbackFinancialSource
    from src.data_client.base import FinancialDataSource
    from src.data_client.financial_data_provider import FinancialDataProvider
    from src.data_client.fmp.financial_source import FMPFinancialSource
    from src.server.app import market_data as md_app
    from src.utils.cache import redis_cache as rc_mod

    key_a = "test-fmp-analyst-merge-aaaa"
    key_b = "test-fmp-analyst-merge-bbbb"
    fp_a = fmp_key_fingerprint(key_a)
    fp_b = fmp_key_fingerprint(key_b)

    redis_double = _InMemoryQuotaRedis()
    monkeypatch.setattr(
        rc_mod,
        "get_cache_client",
        create_autospec(rc_mod.get_cache_client, return_value=redis_double),
    )
    monkeypatch.setattr(
        fmp_mod,
        "quota_marker_reset",
        create_autospec(fmp_mod.quota_marker_reset, return_value=None),
    )

    orig_async_client = httpx.AsyncClient

    def _mock_transport_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        _ = (args, kwargs)

        def _handler(req: httpx.Request) -> httpx.Response:
            used_key = req.headers.get("apikey", "")
            if "price-target-consensus" in req.url.path:
                target = 555.0 if used_key == key_b else 111.0
                return httpx.Response(
                    200,
                    json=[
                        {
                            "targetHigh": target + 10,
                            "targetLow": target - 10,
                            "targetConsensus": target,
                            "targetMedian": target,
                        }
                    ],
                )
            return httpx.Response(
                200,
                json=[{"date": "2026-11-02", "gradingCompany": "FirmA", "newGrade": "Buy"}],
            )

        return orig_async_client(transport=httpx.MockTransport(_handler))

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        create_autospec(orig_async_client, side_effect=_mock_transport_client),
    )

    # --- Scenario 1: Grades from A, yfinance fails -> FMP fallback runs under B, key reverts to A ---
    await fmp_pkg.replace_fmp_client()
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(1, {"FMP_API_KEY": key_a}))
    client_a = await fmp_pkg.get_fmp_client()
    grades_done = asyncio.Event()
    orig_grades = client_a.get_stock_grades

    async def _grades_then_signal(symbol: str, limit: int = 50):
        res = await orig_grades(symbol, limit=limit)
        grades_done.set()
        return res

    monkeypatch.setattr(
        client_a,
        "get_stock_grades",
        create_autospec(orig_grades, side_effect=_grades_then_signal),
    )

    yf_source = create_autospec(FinancialDataSource, instance=True)

    async def _yf_fail_after_rotation(symbol: str):
        _ = symbol
        await grades_done.wait()
        # Rotate A -> B right before yfinance fails over to FMP
        dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(2, {"FMP_API_KEY": key_b}))
        await fmp_pkg.replace_fmp_client()
        raise RuntimeError("yfinance unavailable")

    yf_source.get_analyst_price_targets.side_effect = _yf_fail_after_rotation

    # Wrap FMPFinancialSource so after FMP price-target fallback finishes with B, key reverts to A
    fmp_fin_source = FMPFinancialSource(client_a)
    orig_fmp_pt = fmp_fin_source.get_analyst_price_targets

    async def _fmp_pt_then_revert_to_a(symbol: str):
        res = await orig_fmp_pt(symbol)
        # Revert B -> A right before merged cache write-back
        dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(3, {"FMP_API_KEY": key_a}))
        await fmp_pkg.replace_fmp_client()
        return res

    monkeypatch.setattr(
        fmp_fin_source,
        "get_analyst_price_targets",
        create_autospec(orig_fmp_pt, side_effect=_fmp_pt_then_revert_to_a),
    )

    provider = create_autospec(FinancialDataProvider, instance=True)
    provider.financial = FallbackFinancialSource(fmp=fmp_fin_source, yfinance=yf_source)
    orig_get_fin_provider = dc_pkg.get_financial_data_provider
    monkeypatch.setattr(
        dc_pkg,
        "get_financial_data_provider",
        create_autospec(orig_get_fin_provider, return_value=provider),
    )

    resp_cross = await md_app.get_analyst_data("AAPL", user_id="u1", grade_limit=5)
    assert resp_cross.priceTargets is not None and resp_cross.priceTargets.targetConsensus == 555.0
    assert [g.company for g in resp_cross.grades] == ["FirmA"]
    # Merged cross-client response MUST NOT be written to either bucket A or B
    assert redis_double.store == {}

    # --- Scenario 2: Same live client A serves both FMP fallback price targets and grades ---
    redis_double.store.clear()
    await fmp_pkg.replace_fmp_client()
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(4, {"FMP_API_KEY": key_a}))
    same_client_a = await fmp_pkg.get_fmp_client()

    yf_source_2 = create_autospec(FinancialDataSource, instance=True)
    yf_source_2.get_analyst_price_targets.side_effect = RuntimeError("yfinance empty")
    provider_2 = create_autospec(FinancialDataProvider, instance=True)
    provider_2.financial = FallbackFinancialSource(
        fmp=FMPFinancialSource(same_client_a),
        yfinance=yf_source_2,
    )
    monkeypatch.setattr(
        dc_pkg,
        "get_financial_data_provider",
        create_autospec(orig_get_fin_provider, return_value=provider_2),
    )

    resp_same = await md_app.get_analyst_data("AAPL", user_id="u1", grade_limit=5)
    assert resp_same.priceTargets is not None and resp_same.priceTargets.targetConsensus == 111.0
    assert [g.company for g in resp_same.grades] == ["FirmA"]
    assert f"analyst:v2:{fp_a}:AAPL" in redis_double.store
    assert f"analyst:v2:{fp_b}:AAPL" not in redis_double.store


@pytest.mark.asyncio
async def test_fmp_retry_backoff_rotation_a_to_b_zeros_and_closes_a_without_negative_b_inflight(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When a transient error triggers retry backoff and the FMP key rotates A -> B during
    backoff, client A's in-flight count returns to 0 and its pool closes before switching to B,
    and client B's in-flight count never drops below 0."""
    key_a = "test-fmp-backoff-rotate-aaaa"
    key_b = "test-fmp-backoff-rotate-bbbb"

    monkeypatch.setattr(
        fmp_mod,
        "quota_marker_reset",
        create_autospec(fmp_mod.quota_marker_reset, return_value=None),
    )

    # Scenario 1: Transient HTTP 503 + replace_fmp_client() during backoff
    sent_keys_1: list[str] = []
    observed_b_inflight_1: list[int] = []
    client_b_holder_1: list[fmp_mod.FMPClient] = []
    orig_async_client = httpx.AsyncClient
    orig_sleep = asyncio.sleep

    def _mock_client_1(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        _ = (args, kwargs)

        def _handler(req: httpx.Request) -> httpx.Response:
            used_key = req.headers.get("apikey", "")
            sent_keys_1.append(used_key)
            if used_key == key_a:
                return httpx.Response(503, json={"message": "transient upstream 503"})
            if client_b_holder_1:
                observed_b_inflight_1.append(client_b_holder_1[0]._in_flight)
            return httpx.Response(200, json=[{"symbol": "AAPL", "price": 210.0}])

        return orig_async_client(transport=httpx.MockTransport(_handler))

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        create_autospec(orig_async_client, side_effect=_mock_client_1),
    )

    async def _rotate_with_replace_during_backoff(delay: float) -> None:
        _ = delay
        dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(2, {"FMP_API_KEY": key_b}))
        await fmp_pkg.replace_fmp_client()
        client_b_holder_1.append(await fmp_pkg.get_fmp_client())

    monkeypatch.setattr(
        fmp_mod.asyncio,
        "sleep",
        create_autospec(orig_sleep, side_effect=_rotate_with_replace_during_backoff),
    )

    await fmp_pkg.replace_fmp_client()
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(1, {"FMP_API_KEY": key_a}))
    client_a1 = await fmp_pkg.get_fmp_client()
    rows_1 = await client_a1.get_profile("AAPL")

    assert rows_1 == [{"symbol": "AAPL", "price": 210.0}]
    assert sent_keys_1 == [key_a, key_b]
    assert client_a1._in_flight == 0
    assert client_a1._retired is True
    assert client_a1._client is not None and client_a1._client.is_closed is True
    assert len(client_b_holder_1) == 1
    client_b1 = client_b_holder_1[0]
    assert client_b1 is not client_a1
    assert observed_b_inflight_1 == [1]
    assert client_b1._in_flight == 0

    # Scenario 2: Transient httpx.ConnectError + snapshot-only rotation during backoff (no replace_fmp_client yet)
    sent_keys_2: list[str] = []
    observed_b_inflight_2: list[int] = []
    orig_get_fmp = fmp_pkg.get_fmp_client
    captured_b2: list[fmp_mod.FMPClient] = []

    async def _capture_get_fmp() -> fmp_mod.FMPClient:
        cli = await orig_get_fmp()
        if cli.api_key == key_b:
            captured_b2.append(cli)
        return cli

    monkeypatch.setattr(
        fmp_pkg,
        "get_fmp_client",
        create_autospec(orig_get_fmp, side_effect=_capture_get_fmp),
    )

    def _mock_client_2(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        _ = (args, kwargs)

        def _handler(req: httpx.Request) -> httpx.Response:
            used_key = req.headers.get("apikey", "")
            sent_keys_2.append(used_key)
            if used_key == key_a:
                raise httpx.ConnectError("transient network reset", request=req)
            if captured_b2:
                observed_b_inflight_2.append(captured_b2[-1]._in_flight)
            return httpx.Response(200, json=[{"symbol": "MSFT", "price": 420.0}])

        return orig_async_client(transport=httpx.MockTransport(_handler))

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        create_autospec(orig_async_client, side_effect=_mock_client_2),
    )

    async def _rotate_snapshot_only_during_backoff(delay: float) -> None:
        _ = delay
        dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(4, {"FMP_API_KEY": key_b}))

    monkeypatch.setattr(
        fmp_mod.asyncio,
        "sleep",
        create_autospec(orig_sleep, side_effect=_rotate_snapshot_only_during_backoff),
    )

    await fmp_pkg.replace_fmp_client()
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(3, {"FMP_API_KEY": key_a}))
    client_a2 = await orig_get_fmp()
    rows_2 = await client_a2.get_profile("MSFT")

    assert rows_2 == [{"symbol": "MSFT", "price": 420.0}]
    assert sent_keys_2 == [key_a, key_b]
    assert client_a2._in_flight == 0
    assert client_a2._retired is True
    assert client_a2._client is not None and client_a2._client.is_closed is True
    assert captured_b2 and captured_b2[-1] is not client_a2
    assert observed_b_inflight_2 == [1]
    assert captured_b2[-1]._in_flight == 0


@pytest.mark.asyncio
async def test_coverage_and_consensus_use_managed_fmp_client_across_wait_rotation_and_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Coverage profile lookup, coverage screener, and watchlist consensus all use the shared
    deployment-managed FMP client, honoring key rotation and key clear during quota waits and
    between multi-step consensus FMP calls."""
    from datetime import date

    from src.dalton.coverage import service as coverage_svc
    from src.dalton.watchlist.consensus import WatchlistConsensusAdapter

    key_a = "test-fmp-cov-cons-key-aaaa"
    key_b = "test-fmp-cov-cons-key-bbbb"
    fp_a = fmp_key_fingerprint(key_a)
    fp_b = fmp_key_fingerprint(key_b)

    sent_calls: list[tuple[str, str]] = []
    quota_fps: list[str] = []
    orig_async_client = httpx.AsyncClient

    def _mock_transport_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        _ = (args, kwargs)

        def _handler(req: httpx.Request) -> httpx.Response:
            used_key = req.headers.get("apikey", "")
            path = req.url.path
            sent_calls.append((path, used_key))
            if "company-screener" in path:
                return httpx.Response(
                    200,
                    json=[
                        {
                            "symbol": "NVDA",
                            "companyName": "NVIDIA Corp",
                            "exchangeShortName": "NASDAQ",
                            "country": "US",
                            "sector": "Technology",
                            "industry": "Semiconductors",
                            "marketCap": 3_000_000_000_000,
                            "isActivelyTrading": True,
                            "isEtf": False,
                            "isFund": False,
                        }
                    ],
                )
            if "analyst-estimates" in path:
                return httpx.Response(
                    200,
                    json=[
                        {
                            "symbol": "AAPL",
                            "date": "2027-09-30",
                            "epsAvg": 8.5,
                            "numAnalystsEps": 35,
                        },
                        {
                            "symbol": "AAPL",
                            "date": "2028-09-30",
                            "epsAvg": 9.4,
                            "numAnalystsEps": 32,
                        },
                    ],
                )
            if "income-statement" in path:
                return httpx.Response(
                    200,
                    json=[
                        {
                            "symbol": "AAPL",
                            "date": "2026-09-30",
                            "reportedCurrency": "USD",
                        }
                    ],
                )
            if "profile" in path:
                return httpx.Response(
                    200,
                    json=[
                        {
                            "symbol": "AAPL",
                            "companyName": "Apple Inc.",
                            "exchangeShortName": "NASDAQ",
                            "country": "US",
                            "sector": "Technology",
                            "industry": "Consumer Electronics",
                            "currency": "USD",
                            "mktCap": 3_500_000_000_000,
                            "isAdr": False,
                        }
                    ],
                )
            return httpx.Response(404, json={"message": "unexpected path"})

        return orig_async_client(transport=httpx.MockTransport(_handler))

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        create_autospec(orig_async_client, side_effect=_mock_transport_client),
    )

    rev = 100
    wait_action = "rotate"

    async def _quota_hook(key_fp: str | None = None) -> float | None:
        nonlocal rev
        quota_fps.append(key_fp or "")
        if key_fp == fp_a:
            rev += 1
            if wait_action == "rotate":
                dc_snapshot.set_active_snapshot(
                    dc_snapshot.build_snapshot(rev, {"FMP_API_KEY": key_b})
                )
                await fmp_pkg.replace_fmp_client()
            elif wait_action == "clear":
                dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(rev, {}))
                await fmp_pkg.replace_fmp_client()
        return None

    monkeypatch.setattr(
        fmp_mod,
        "quota_marker_reset",
        create_autospec(fmp_mod.quota_marker_reset, side_effect=_quota_hook),
    )

    # --- 1. coverage._lookup_via_fmp_profile: rotate during wait ---
    wait_action = "rotate"
    sent_calls.clear()
    quota_fps.clear()
    await fmp_pkg.replace_fmp_client()
    rev += 1
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(rev, {"FMP_API_KEY": key_a}))
    profile_hit = await coverage_svc._lookup_via_fmp_profile("AAPL")
    assert profile_hit is not None and profile_hit["ticker"] == "AAPL"
    assert quota_fps == [fp_a, fp_b]
    assert [k for _, k in sent_calls] == [key_b]

    # --- 2. coverage._lookup_via_fmp_profile: clear during wait ---
    wait_action = "clear"
    sent_calls.clear()
    quota_fps.clear()
    await fmp_pkg.replace_fmp_client()
    rev += 1
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(rev, {"FMP_API_KEY": key_a}))
    with pytest.raises(coverage_svc.MarketDataUnavailable) as prof_clear_exc:
        await coverage_svc._lookup_via_fmp_profile("AAPL")
    assert prof_clear_exc.value.provider == "fmp"
    assert prof_clear_exc.value.status_code == 503
    assert quota_fps == [fp_a]
    assert sent_calls == []

    # --- 3. coverage._fetch_fmp_screener_rows: rotate during wait ---
    wait_action = "rotate"
    sent_calls.clear()
    quota_fps.clear()
    await fmp_pkg.replace_fmp_client()
    rev += 1
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(rev, {"FMP_API_KEY": key_a}))
    screener_rows = await coverage_svc._fetch_fmp_screener_rows({"country": "US", "limit": 10})
    assert [r["symbol"] for r in screener_rows] == ["NVDA"]
    assert quota_fps == [fp_a, fp_b]
    assert [k for _, k in sent_calls] == [key_b]

    # --- 4. coverage._fetch_fmp_screener_rows: clear during wait ---
    wait_action = "clear"
    sent_calls.clear()
    quota_fps.clear()
    await fmp_pkg.replace_fmp_client()
    rev += 1
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(rev, {"FMP_API_KEY": key_a}))
    with pytest.raises(coverage_svc.MarketDataUnavailable) as scr_clear_exc:
        await coverage_svc._fetch_fmp_screener_rows({"country": "US", "limit": 10})
    assert scr_clear_exc.value.provider == "fmp"
    assert scr_clear_exc.value.status_code == 503
    assert quota_fps == [fp_a]
    assert sent_calls == []

    # --- 5. watchlist.consensus._fetch_from_fmp_with_rows: rotate during wait ---
    adapter = WatchlistConsensusAdapter(today_fn=lambda: date(2026, 11, 28))
    wait_action = "rotate"
    sent_calls.clear()
    quota_fps.clear()
    await fmp_pkg.replace_fmp_client()
    rev += 1
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(rev, {"FMP_API_KEY": key_a}))
    rec_rot, _rows_rot, _rolled_rot = await adapter._fetch_from_fmp_with_rows("AAPL")
    assert rec_rot is not None
    assert rec_rot.fy1_eps == 8.5
    assert rec_rot.estimate_currency == "USD"
    assert quota_fps[:2] == [fp_a, fp_b]
    assert all(k == key_b for _, k in sent_calls)
    assert len(sent_calls) == 3

    # --- 6. watchlist.consensus._fetch_from_fmp_with_rows: clear during wait ---
    wait_action = "clear"
    sent_calls.clear()
    quota_fps.clear()
    await fmp_pkg.replace_fmp_client()
    rev += 1
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(rev, {"FMP_API_KEY": key_a}))
    with pytest.raises(FMPRequestError) as cons_wait_clear_exc:
        await adapter._fetch_from_fmp_with_rows("AAPL")
    assert cons_wait_clear_exc.value.status_code == 503
    assert quota_fps == [fp_a]
    assert sent_calls == []

    # --- 7. watchlist.consensus: rotate AFTER estimates, BEFORE income statement ---
    wait_action = "noop"
    sent_calls.clear()
    quota_fps.clear()

    def _mid_rotate_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        _ = (args, kwargs)

        def _handler(req: httpx.Request) -> httpx.Response:
            nonlocal rev
            used_key = req.headers.get("apikey", "")
            path = req.url.path
            sent_calls.append((path, used_key))
            if "analyst-estimates" in path:
                # Rotate A -> B right after estimates return, before income-statement runs
                rev += 1
                dc_snapshot.set_active_snapshot(
                    dc_snapshot.build_snapshot(rev, {"FMP_API_KEY": key_b})
                )
                return httpx.Response(
                    200,
                    json=[
                        {"symbol": "AAPL", "date": "2027-09-30", "epsAvg": 8.5, "numAnalystsEps": 35}
                    ],
                )
            if "income-statement" in path:
                return httpx.Response(
                    200,
                    json=[{"symbol": "AAPL", "date": "2026-09-30", "reportedCurrency": "USD"}],
                )
            return httpx.Response(
                200,
                json=[{"symbol": "AAPL", "companyName": "Apple Inc.", "currency": "USD", "isAdr": False}],
            )

        return orig_async_client(transport=httpx.MockTransport(_handler))

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        create_autospec(orig_async_client, side_effect=_mid_rotate_client),
    )
    await fmp_pkg.replace_fmp_client()
    rev += 1
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(rev, {"FMP_API_KEY": key_a}))
    client_before_mid = await fmp_pkg.get_fmp_client()
    rec_mid, _, _ = await adapter._fetch_from_fmp_with_rows("AAPL")
    assert rec_mid is not None and rec_mid.estimate_currency == "USD"
    assert [k for _, k in sent_calls] == [key_a, key_b, key_b]
    assert client_before_mid._retired is True
    assert client_before_mid._in_flight == 0

    # --- 8. watchlist.consensus: clear AFTER estimates, BEFORE income statement ---
    sent_calls.clear()

    def _mid_clear_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        _ = (args, kwargs)

        def _handler(req: httpx.Request) -> httpx.Response:
            nonlocal rev
            used_key = req.headers.get("apikey", "")
            path = req.url.path
            sent_calls.append((path, used_key))
            if "analyst-estimates" in path:
                rev += 1
                dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(rev, {}))
                return httpx.Response(
                    200,
                    json=[
                        {"symbol": "AAPL", "date": "2027-09-30", "epsAvg": 8.5, "numAnalystsEps": 35}
                    ],
                )
            return httpx.Response(200, json=[{"reportedCurrency": "SHOULD_NOT_SEND"}])

        return orig_async_client(transport=httpx.MockTransport(_handler))

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        create_autospec(orig_async_client, side_effect=_mid_clear_client),
    )
    await fmp_pkg.replace_fmp_client()
    rev += 1
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(rev, {"FMP_API_KEY": key_a}))
    with pytest.raises(FMPRequestError) as mid_clear_exc:
        await adapter._fetch_from_fmp_with_rows("AAPL")
    assert mid_clear_exc.value.status_code == 503
    assert len(sent_calls) == 1
    assert "analyst-estimates" in sent_calls[0][0]
