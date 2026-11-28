"""Unit tests for plugin marketplace credential snapshot/cache/redaction and APNs rotation (§2.3, §2.4)."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import create_autospec

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from src.dalton.deployment_credentials import catalog as dc_catalog
from src.dalton.deployment_credentials import snapshot as dc_snapshot
from src.server.services.plugins import fetch as plugin_fetch
from src.server.services.plugins import marketplace as plugin_marketplace
from src.server.services.plugins import source as plugin_source
from src.server.services.push import apns as apns_mod
from src.server.services.setup_settings import environment as setup_env


class _InMemoryCacheClient:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    async def get(self, key: str) -> Any:
        return self.data.get(key)

    async def set(self, key: str, value: Any, ttl: int | None = None) -> None:
        _ = ttl
        self.data[key] = value


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "PLUGIN_MARKETPLACE_URL",
        "PLUGIN_MARKETPLACE_TOKEN",
        "APNS_KEY_ID",
        "APNS_TEAM_ID",
        "APNS_PRIVATE_KEY",
        "APNS_PRIVATE_KEY_PATH",
        "APNS_BUNDLE_IDS",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(setup_env, "_at_start", {})
    monkeypatch.setattr(dc_catalog, "DEFAULT_MAX_BATCH", 2)
    dc_snapshot.reset_active_snapshot_for_test()
    yield
    dc_snapshot.reset_active_snapshot_for_test()


@pytest.mark.asyncio
async def test_marketplace_single_revision_snapshot_and_cache_key_isolation(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from src.server.services.plugins.errors import PluginFatal

    url_v1 = "https://github.com/acme/plugins-v1"
    token_v1 = "ghp_secret_marketplace_token_v1_0001"
    url_v2 = "https://github.com/acme/plugins-v2"
    token_v2 = "ghp_secret_marketplace_token_v2_0002"

    fake_redis = _InMemoryCacheClient()
    monkeypatch.setattr(
        plugin_marketplace,
        "get_cache_client",
        create_autospec(plugin_marketplace.get_cache_client, return_value=fake_redis),
    )

    captured_calls: list[tuple[str, str | None]] = []

    async def _fake_fetch_catalog(
        url: str,
        *,
        marketplace: dc_snapshot.MarketplaceCredentialSnapshot | None = None,
    ) -> plugin_marketplace.Catalog:
        captured_calls.append((url, marketplace.token if marketplace else None))
        return plugin_marketplace.Catalog(
            vocabulary=plugin_marketplace.MarketplaceVocabulary(),
            entries=[],
        )

    orig_fetch_catalog = plugin_marketplace._fetch_catalog
    monkeypatch.setattr(
        plugin_marketplace,
        "_fetch_catalog",
        create_autospec(orig_fetch_catalog, side_effect=_fake_fetch_catalog),
    )

    # Revision 1 -> cached under plugin-marketplace:v4:r1:<url_fp> (no URL plaintext in key)
    dc_snapshot.set_active_snapshot(
        dc_snapshot.build_snapshot(
            1,
            {"PLUGIN_MARKETPLACE_URL": url_v1, "PLUGIN_MARKETPLACE_TOKEN": token_v1},
        )
    )
    snap_v1 = dc_snapshot.get_marketplace_credentials()
    assert snap_v1.revision == 1
    assert snap_v1.url == url_v1
    assert snap_v1.token == token_v1

    fp_v1 = dc_snapshot.marketplace_url_fingerprint(url_v1)
    res1 = await plugin_marketplace.load_marketplace(marketplace=snap_v1)
    assert res1 is not None
    assert f"{plugin_marketplace._CACHE_PREFIX}r1:{fp_v1}" in fake_redis.data
    assert all(url_v1 not in k for k in fake_redis.data)

    # Revision 2 with same URL uses a distinct revision-scoped cache key
    dc_snapshot.set_active_snapshot(
        dc_snapshot.build_snapshot(
            2,
            {"PLUGIN_MARKETPLACE_URL": url_v1, "PLUGIN_MARKETPLACE_TOKEN": token_v2},
        )
    )
    snap_v2 = dc_snapshot.get_marketplace_credentials()
    res2 = await plugin_marketplace.load_marketplace(marketplace=snap_v2)
    assert res2 is not None
    assert f"{plugin_marketplace._CACHE_PREFIX}r2:{fp_v1}" in fake_redis.data
    assert captured_calls == [(url_v1, token_v1), (url_v1, token_v2)]

    # Verify resolve_url_source captures one snapshot and forwards it to lists_source + fetch_plugin_source
    seen_snaps: list[int] = []

    async def _spy_lists(
        url: str,
        *,
        marketplace: dc_snapshot.MarketplaceCredentialSnapshot | None = None,
    ) -> bool:
        _ = url
        seen_snaps.append(marketplace.revision if marketplace else -1)
        # Mutate active snapshot mid-request to prove resolve_url_source keeps the captured one!
        dc_snapshot.set_active_snapshot(
            dc_snapshot.build_snapshot(
                9,
                {"PLUGIN_MARKETPLACE_URL": url_v2, "PLUGIN_MARKETPLACE_TOKEN": token_v2},
            )
        )
        return True

    async def _spy_fetch(
        url: str,
        *,
        listed: bool = False,
        marketplace: dc_snapshot.MarketplaceCredentialSnapshot | None = None,
    ) -> tuple[bytes, str]:
        _ = (url, listed)
        seen_snaps.append(marketplace.revision if marketplace else -1)
        return b"fake-tarball", "plugins/demo"

    monkeypatch.setattr(
        plugin_marketplace,
        "lists_source",
        create_autospec(plugin_marketplace.lists_source, side_effect=_spy_lists),
    )
    monkeypatch.setattr(
        plugin_source,
        "fetch_plugin_source",
        create_autospec(plugin_fetch.fetch_plugin_source, side_effect=_spy_fetch),
    )

    pkg = await plugin_source.resolve_url_source(f"{url_v1}/tree/HEAD/plugins/demo", None)
    assert pkg.raw == b"fake-tarball"
    assert seen_snaps == [2, 2]

    # Failure logging in marketplace.py logs ONLY the hostname (never path, query, or token)
    async def _boom_fetch(
        url: str,
        *,
        marketplace: dc_snapshot.MarketplaceCredentialSnapshot | None = None,
    ) -> plugin_marketplace.Catalog:
        _ = (url, marketplace)
        raise PluginFatal("catalog unavailable")

    monkeypatch.setattr(
        plugin_marketplace,
        "_fetch_catalog",
        create_autospec(orig_fetch_catalog, side_effect=_boom_fetch),
    )
    secret_path_url = "https://catalog.example.org/private-org/secret-repo"
    snap_fail = dc_snapshot.MarketplaceCredentialSnapshot(
        url=secret_path_url, token=token_v2, revision=10
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        with pytest.raises(PluginFatal):
            await plugin_marketplace.load_marketplace(marketplace=snap_fail)
    assert "catalog.example.org" in caplog.text
    assert dc_snapshot.marketplace_url_fingerprint(secret_path_url) in caplog.text
    assert "private-org" not in caplog.text
    assert "secret-repo" not in caplog.text
    assert token_v2 not in caplog.text


@pytest.mark.asyncio
async def test_marketplace_and_fetch_map_exceptions_to_fixed_safe_messages_without_leaking_raw_errors(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import httpx2

    from src.server.services.plugins.errors import PluginFatal
    from src.server.utils.egress_guard import EgressBlockedError

    secret_redirect_token = "sig_secret_redirect_token_987654"
    secret_header_value = "Bearer ghp_leaked_header_secret_4321"
    catalog_url = "https://github.com/acme/private-plugins"

    fake_redis = _InMemoryCacheClient()
    monkeypatch.setattr(
        plugin_marketplace,
        "get_cache_client",
        create_autospec(plugin_marketplace.get_cache_client, return_value=fake_redis),
    )

    orig_pin_public_url = plugin_fetch.pin_public_url
    orig_pinned_stream_client = plugin_fetch.pinned_stream_client

    # 1. fetch_plugin_source maps EgressBlockedError with sensitive text to fixed safe code/message
    async def _blocked_pin(url: str) -> Any:
        _ = url
        raise EgressBlockedError(
            f"blocked https://internal.local/tar?token={secret_redirect_token} hdr={secret_header_value}"
        )

    monkeypatch.setattr(
        plugin_fetch,
        "pin_public_url",
        create_autospec(orig_pin_public_url, side_effect=_blocked_pin),
    )

    caplog.clear()
    with caplog.at_level(logging.WARNING):
        with pytest.raises(PluginFatal) as exc_info:
            await plugin_fetch.fetch_plugin_source(catalog_url, listed=True)
    assert exc_info.value.code == "egress_blocked"
    assert secret_redirect_token not in str(exc_info.value)
    assert secret_header_value not in str(exc_info.value)
    assert secret_redirect_token not in caplog.text
    assert secret_header_value not in caplog.text
    assert "github.com" in caplog.text
    assert "EgressBlockedError" in caplog.text

    # 2. load_marketplace caches and raises fixed safe message even on raw transport exception
    async def _ok_pin(url: str) -> Any:
        return url

    @asynccontextmanager
    async def _failing_stream_client(target: Any, *, max_bytes: int):
        _ = (target, max_bytes)
        fake_http = create_autospec(httpx.AsyncClient, instance=True)
        fake_http.get.side_effect = httpx2.ConnectError(
            f"connect failed https://secret-host.internal/x?token={secret_redirect_token} {secret_header_value}"
        )
        yield fake_http

    monkeypatch.setattr(
        plugin_fetch,
        "pin_public_url",
        create_autospec(orig_pin_public_url, side_effect=_ok_pin),
    )
    monkeypatch.setattr(
        plugin_fetch,
        "pinned_stream_client",
        create_autospec(orig_pinned_stream_client, side_effect=_failing_stream_client),
    )

    snap = dc_snapshot.MarketplaceCredentialSnapshot(
        revision=42, url=catalog_url, token="ghp_private_catalog_token_0042"
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        with pytest.raises(PluginFatal) as mp_exc:
            await plugin_marketplace.load_marketplace(marketplace=snap)

    assert mp_exc.value.code == "network_error"
    assert str(mp_exc.value) == "the plugin catalog could not be reached"
    assert secret_redirect_token not in str(mp_exc.value)
    assert secret_header_value not in str(mp_exc.value)
    assert secret_redirect_token not in caplog.text
    assert secret_header_value not in caplog.text
    assert "github.com" in caplog.text
    assert "PluginFatal" in caplog.text

    catalog_fp = dc_snapshot.marketplace_url_fingerprint(catalog_url)
    cached_entry = fake_redis.data[f"{plugin_marketplace._CACHE_PREFIX}r42:{catalog_fp}"]
    assert all(catalog_url not in k for k in fake_redis.data)
    assert cached_entry == {
        "error": "the plugin catalog could not be reached",
        "error_code": "network_error",
    }
    # Replaying cached failure returns the same fixed safe message
    with pytest.raises(PluginFatal) as replay_exc:
        await plugin_marketplace.load_marketplace(marketplace=snap)
    assert str(replay_exc.value) == "the plugin catalog could not be reached"
    assert replay_exc.value.code == "network_error"


@pytest.mark.asyncio
async def test_apns_client_retire_drains_inflight_forwards_on_rotation_and_terminates_on_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _gen_pem() -> str:
        priv = ec.generate_private_key(ec.SECP256R1())
        return priv.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii")

    pem_1 = _gen_pem()
    pem_2 = _gen_pem()

    started = asyncio.Event()
    release = asyncio.Event()

    async def _slow_handler(request: httpx.Request) -> httpx.Response:
        _ = request
        started.set()
        await release.wait()
        return httpx.Response(200)

    async def _fast_handler(request: httpx.Request) -> httpx.Response:
        _ = request
        return httpx.Response(200)

    from src.server.services.push.config import ApnsConfig

    old_client = apns_mod.ApnsClient(
        ApnsConfig(
            key_id="KEYID11111",
            team_id="TEAMID1111",
            private_key=pem_1,
            bundle_ids=frozenset({"com.example.app"}),
        ),
        transport=httpx.MockTransport(_slow_handler),
    )
    new_client = apns_mod.ApnsClient(
        ApnsConfig(
            key_id="KEYID22222",
            team_id="TEAMID2222",
            private_key=pem_2,
            bundle_ids=frozenset({"com.example.app"}),
        ),
        transport=httpx.MockTransport(_fast_handler),
    )

    async def _get_active_apns() -> apns_mod.ApnsClient | None:
        return apns_mod._client

    monkeypatch.setattr(apns_mod, "_client", old_client)
    monkeypatch.setattr(
        apns_mod,
        "get_apns_client",
        create_autospec(apns_mod.get_apns_client, side_effect=_get_active_apns),
    )

    async def _do_send(client: apns_mod.ApnsClient) -> apns_mod.ApnsResult:
        return await client.send(
            token="a" * 64,
            bundle_id="com.example.app",
            payload={"aps": {"alert": "hi"}},
            environment="production",
            deadline=time.time() + 10,
        )

    # Start an in-flight send on old_client
    inflight_task = asyncio.create_task(_do_send(old_client))
    await asyncio.wait_for(started.wait(), timeout=2.0)

    # Rotate shared client -> retire old_client (retains in-flight send until drained)
    monkeypatch.setattr(apns_mod, "_client", new_client)
    retire_task = asyncio.create_task(old_client.retire())
    await asyncio.sleep(0)
    assert old_client._retired is True

    # A new send arriving on the held old_client reference forwards to new_client
    forwarded_result = await asyncio.wait_for(_do_send(old_client), timeout=2.0)
    assert forwarded_result.outcome is apns_mod.ApnsOutcome.SENT

    # Let the in-flight send finish -> old_client finishes closing cleanly
    release.set()
    inflight_result = await asyncio.wait_for(inflight_task, timeout=2.0)
    assert inflight_result.outcome is apns_mod.ApnsOutcome.SENT
    await asyncio.wait_for(retire_task, timeout=2.0)
    assert old_client._http.is_closed is True

    # Clear shared client (None) -> held reference terminates cleanly (REJECTED without PRUNE/RETRY)
    monkeypatch.setattr(apns_mod, "_client", None)
    await new_client.retire()
    cleared_result = await asyncio.wait_for(_do_send(new_client), timeout=2.0)
    assert cleared_result.outcome is apns_mod.ApnsOutcome.REJECTED
    assert cleared_result.reason == "push_disabled"


def test_marketplace_fetch_uses_passed_snapshot_over_module_globals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hops: list[tuple[str, dict[str, str]]] = []

    async def _pin(url: str) -> str:
        return url

    @asynccontextmanager
    async def _client(target: str, max_bytes: int | None = None):
        _ = (target, max_bytes)

        async def _get(url: str, headers: dict[str, str] | None = None) -> Any:
            hops.append((url, dict(headers or {})))
            if url.startswith("https://api.github.com/"):
                return httpx.Response(
                    302,
                    headers={"location": "https://codeload.github.com/acme/repo/tar.gz/HEAD"},
                )
            return httpx.Response(200, content=b"ok-archive")

        fake_client = create_autospec(httpx.AsyncClient, instance=True)
        fake_client.get.side_effect = _get
        yield fake_client

    monkeypatch.setattr(
        plugin_fetch,
        "pin_public_url",
        create_autospec(plugin_fetch.pin_public_url, side_effect=_pin),
    )
    monkeypatch.setattr(
        plugin_fetch,
        "pinned_stream_client",
        create_autospec(plugin_fetch.pinned_stream_client, side_effect=_client),
    )
    monkeypatch.setattr(plugin_fetch, "PLUGIN_MARKETPLACE_URL", "")
    monkeypatch.setattr(plugin_fetch, "PLUGIN_MARKETPLACE_TOKEN", "")

    snap = dc_snapshot.MarketplaceCredentialSnapshot(
        url="https://github.com/acme/repo",
        token="ghp_snap_only_token_0001",
        revision=5,
    )
    body, subdir = asyncio.run(
        plugin_fetch.fetch_plugin_source(
            "https://github.com/acme/repo/tree/HEAD/plugins/sample",
            listed=True,
            marketplace=snap,
        )
    )
    assert body == b"ok-archive"
    assert subdir == "plugins/sample"
    assert hops[0][0].startswith("https://api.github.com/")
    assert hops[0][1].get("Authorization") == "Bearer ghp_snap_only_token_0001"
    # Redirect hop to codeload must NOT carry the GitHub token
    assert "Authorization" not in hops[1][1]


@pytest.mark.asyncio
async def test_signed_archive_marketplace_url_hides_signature_in_cache_logs_and_catalog_response(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Signed archive URLs never leak signatures into Redis keys, logs, or catalog responses,
    while server-side downloads for listed plugins still use the server-held signed archive URL."""
    import io
    import json
    import zipfile

    import httpx2

    from src.server.app import marketplace as mp_api
    from src.server.services.plugins.errors import PluginFatal

    sig = "SIG_TOP_SECRET_987654321"
    frag_secret = "FRAG_SECRET_123456"
    signed_url = f"https://cdn.example.com/private/catalog.tar.gz?X-Amz-Signature={sig}#{frag_secret}"
    url_fp = dc_snapshot.marketplace_url_fingerprint(signed_url)

    # Build a valid zip catalog archive with a relative-path plugin
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "marketplace.json",
            json.dumps(
                {
                    "name": "signed-catalog",
                    "plugins": [{"name": "wind", "source": "./plugins/wind"}],
                }
            ),
        )
        zf.writestr("plugins/wind/plugin.json", json.dumps({"name": "wind", "version": "1.0.0"}))
    archive_bytes = buf.getvalue()

    fake_redis = _InMemoryCacheClient()
    monkeypatch.setattr(
        plugin_marketplace,
        "get_cache_client",
        create_autospec(plugin_marketplace.get_cache_client, return_value=fake_redis),
    )

    fetched_urls: list[str] = []

    async def _ok_pin(url: str) -> str:
        return url

    @asynccontextmanager
    async def _ok_stream_client(target: Any, *, max_bytes: int):
        _ = (target, max_bytes)

        async def _get(url: str, headers: dict[str, str] | None = None) -> httpx.Response:
            _ = headers
            fetched_urls.append(url)
            return httpx.Response(200, content=archive_bytes)

        fake_http = create_autospec(httpx.AsyncClient, instance=True)
        fake_http.get.side_effect = _get
        yield fake_http

    orig_pin = plugin_fetch.pin_public_url
    orig_stream = plugin_fetch.pinned_stream_client
    monkeypatch.setattr(plugin_fetch, "pin_public_url", create_autospec(orig_pin, side_effect=_ok_pin))
    monkeypatch.setattr(
        plugin_fetch,
        "pinned_stream_client",
        create_autospec(orig_stream, side_effect=_ok_stream_client),
    )

    dc_snapshot.set_active_snapshot(
        dc_snapshot.build_snapshot(7, {"PLUGIN_MARKETPLACE_URL": signed_url})
    )
    monkeypatch.setattr(
        mp_api,
        "list_plugins",
        create_autospec(mp_api.list_plugins, return_value=[]),
    )
    monkeypatch.setattr(
        mp_api,
        "source_icon_urls",
        create_autospec(mp_api.source_icon_urls, return_value={}),
    )

    # 1. Catalog API response: entry source_url strips query and original fragment (no signature!)
    api_resp = await mp_api.get_marketplace(user_id="user-1")
    assert api_resp.configured is True
    assert len(api_resp.entries) == 1
    entry_source_url = api_resp.entries[0].source_url
    assert sig not in entry_source_url
    assert frag_secret not in entry_source_url
    assert "?" not in entry_source_url
    assert entry_source_url == "https://cdn.example.com/private/catalog.tar.gz#subdir=plugins/wind"
    dumped_resp = api_resp.model_dump_json()
    assert sig not in dumped_resp
    assert frag_secret not in dumped_resp

    # 2. Redis cache keys contain only the URL fingerprint, never URL plaintext or signature
    expected_key = f"{plugin_marketplace._CACHE_PREFIX}r7:{url_fp}"
    assert expected_key in fake_redis.data
    for k in fake_redis.data:
        assert sig not in k
        assert frag_secret not in k
        assert "cdn.example.com" not in k
        assert "catalog.tar.gz" not in k

    # 3. Installing the catalog entry resolves the server-held signed archive URL on the server side
    #    while keeping the stored source_ref sanitized (without signature).
    fetched_urls.clear()
    pkg = await plugin_source.resolve_url_source(entry_source_url, None)
    assert pkg.raw == archive_bytes
    assert pkg.subdir == "plugins/wind"
    assert pkg.source_ref == entry_source_url
    assert sig not in (pkg.source_ref or "")
    assert fetched_urls == [f"https://cdn.example.com/private/catalog.tar.gz?X-Amz-Signature={sig}"]

    # 4. Failure logs print ONLY hostname and URL fingerprint (never path, query signature, or fragment)
    @asynccontextmanager
    async def _fail_stream_client(target: Any, *, max_bytes: int):
        _ = (target, max_bytes)
        fake_http = create_autospec(httpx.AsyncClient, instance=True)
        fake_http.get.side_effect = httpx2.ConnectError(f"failed {signed_url}")
        yield fake_http

    monkeypatch.setattr(
        plugin_fetch,
        "pinned_stream_client",
        create_autospec(orig_stream, side_effect=_fail_stream_client),
    )
    fake_redis.data.clear()
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        with pytest.raises(PluginFatal) as exc_info:
            await plugin_marketplace.load_marketplace(
                marketplace=dc_snapshot.MarketplaceCredentialSnapshot(
                    revision=8, url=signed_url, token=""
                )
            )
    assert sig not in str(exc_info.value)
    assert sig not in caplog.text
    assert frag_secret not in caplog.text
    assert "catalog.tar.gz" not in caplog.text
    assert "cdn.example.com" in caplog.text
    assert url_fp in caplog.text
    assert f"{plugin_marketplace._CACHE_PREFIX}r8:{url_fp}" in fake_redis.data
    assert all(sig not in k for k in fake_redis.data)
