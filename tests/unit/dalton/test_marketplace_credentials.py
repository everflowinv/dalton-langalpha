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


@pytest.mark.asyncio
async def test_fetch_plugin_source_strips_query_and_fragment_in_real_httpx2_info_logs(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Real httpx2.AsyncClient + MockTransport at INFO level strips signatures on hop 0 and redirect hops."""
    import httpx2

    from src.config import logging_config
    from src.dalton.deployment_credentials.http_log_filter import (
        HTTP_CLIENT_LOGGER_NAMES,
        install_http_log_sanitizers,
    )

    hop0_sig = "HOP0_SIGNED_ARCHIVE_SECRET_888111"
    hop0_frag = "HOP0_FRAG_SECRET_999222"
    redirect_sig = "REDIRECT_CODELOAD_TOKEN_777333"
    redirect_frag = "REDIRECT_FRAG_666444"
    github_token = "ghp_private_catalog_token_555000"

    seen_requests: list[tuple[str, str | None]] = []

    def _transport_handler(request: httpx2.Request) -> httpx2.Response:
        seen_requests.append((str(request.url), request.headers.get("authorization")))
        if request.url.host == "api.github.com":
            return httpx2.Response(
                302,
                headers={
                    "Location": (
                        "https://codeload.github.com/acme/private-catalog/legacy.tar.gz/main"
                        f"?token={redirect_sig}#{redirect_frag}"
                    )
                },
            )
        if request.url.host == "cdn.example.com" and request.url.path == "/hop0/catalog.tar.gz":
            return httpx2.Response(
                302,
                headers={
                    "Location": (
                        "https://storage.example.com/signed/bundle.tar.gz"
                        f"?X-Amz-Signature={redirect_sig}#{redirect_frag}"
                    )
                },
            )
        return httpx2.Response(200, content=b"PK\x03\x04fake-archive")

    transport = httpx2.MockTransport(_transport_handler)

    async def _fake_pin(url: str) -> str:
        return url

    def _real_client_with_mock_transport(target: Any, *, max_bytes: int):
        _ = (target, max_bytes)
        return httpx2.AsyncClient(
            transport=transport,
            follow_redirects=False,
            trust_env=False,
        )

    monkeypatch.setattr(
        plugin_fetch,
        "pin_public_url",
        create_autospec(plugin_fetch.pin_public_url, side_effect=_fake_pin),
    )
    monkeypatch.setattr(
        plugin_fetch,
        "pinned_stream_client",
        create_autospec(
            plugin_fetch.pinned_stream_client,
            side_effect=_real_client_with_mock_transport,
        ),
    )

    # Verify configure_logging attaches the HTTP URL query-stripping filter even if httpx2 is set to INFO
    monkeypatch.setattr(
        logging_config,
        "get_module_log_levels",
        create_autospec(
            logging_config.get_module_log_levels,
            return_value={"httpx2": "INFO", "httpcore2": "DEBUG"},
        ),
    )
    logging_config.configure_logging(force=True)
    # configure_logging(force=True) resets root handlers via basicConfig(force=True);
    # re-attach caplog's handler so caplog captures real httpx2 INFO records.
    root_logger = logging.getLogger()
    if caplog.handler not in root_logger.handlers:
        root_logger.addHandler(caplog.handler)
    install_http_log_sanitizers()
    for logger_name in HTTP_CLIENT_LOGGER_NAMES:
        assert logging.getLogger(logger_name).filters

    # Case A: Signed direct archive URL on hop 0 redirecting to another signed URL on hop 1
    signed_hop0_url = (
        f"https://cdn.example.com/hop0/catalog.tar.gz"
        f"?X-Amz-Signature={hop0_sig}#{hop0_frag}"
    )
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="httpx2"):
        raw_a, _subdir_a = await plugin_fetch.fetch_plugin_source(
            signed_hop0_url,
            listed=True,
            marketplace=dc_snapshot.MarketplaceCredentialSnapshot(
                revision=10, url=signed_hop0_url, token=""
            ),
        )
    assert raw_a == b"PK\x03\x04fake-archive"
    # Confirm real httpx2 INFO request logs were actually emitted for both hops
    httpx2_lines = [r.getMessage() for r in caplog.records if r.name == "httpx2"]
    assert any("https://cdn.example.com/hop0/catalog.tar.gz" in line for line in httpx2_lines)
    assert any("https://storage.example.com/signed/bundle.tar.gz" in line for line in httpx2_lines)
    assert hop0_sig not in caplog.text
    assert hop0_frag not in caplog.text
    assert redirect_sig not in caplog.text
    assert redirect_frag not in caplog.text
    assert "X-Amz-Signature" not in caplog.text

    # Case B: Private GitHub repo tarball API redirecting to signed codeload URL (?token=...)
    seen_requests.clear()
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="httpx2"):
        raw_b, _subdir_b = await plugin_fetch.fetch_plugin_source(
            "https://github.com/acme/private-catalog",
            listed=True,
            marketplace=dc_snapshot.MarketplaceCredentialSnapshot(
                revision=11,
                url="https://github.com/acme/private-catalog",
                token=github_token,
            ),
        )
    assert raw_b == b"PK\x03\x04fake-archive"
    httpx2_lines_b = [r.getMessage() for r in caplog.records if r.name == "httpx2"]
    assert any("https://api.github.com/repos/acme/private-catalog/tarball/HEAD" in line for line in httpx2_lines_b)
    assert any("https://codeload.github.com/acme/private-catalog/legacy.tar.gz/main" in line for line in httpx2_lines_b)
    assert redirect_sig not in caplog.text
    assert redirect_frag not in caplog.text
    assert github_token not in caplog.text
    assert "?token=" not in caplog.text


@pytest.mark.asyncio
async def test_legacy_signed_archive_relative_plugin_recognized_updated_and_projected_without_signature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A relative-path plugin installed pre-upgrade from a signed direct-archive catalog
    is recognized as installed, can be updated (both via catalog source_url and direct update)
    with server-resolved signed download, refuses mismatched subdirs, and never leaks signatures
    in PluginInfo or marketplace responses."""
    import io
    import json
    import zipfile

    from src.server.app import marketplace as mp_api
    from src.server.models.plugin import plugin_row_to_info
    from src.server.services.plugins.errors import PluginRefused

    old_sig = "LEGACY_OLD_SIG_111222"
    cur_sig = "CURRENT_SERVER_SIG_333444"
    cur_archive_signed = f"https://cdn.example.com/private/catalog.tar.gz?X-Amz-Signature={cur_sig}"
    legacy_stored_ref = (
        f"https://cdn.example.com/private/catalog.tar.gz"
        f"?X-Amz-Signature={old_sig}#subdir=plugins/wind"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "marketplace.json",
            json.dumps(
                {
                    "name": "signed-catalog",
                    "plugins": [
                        {"name": "wind", "source": "./plugins/wind"},
                        {"name": "tide", "source": "./plugins/tide"},
                    ],
                }
            ),
        )
        zf.writestr("plugins/wind/plugin.json", json.dumps({"name": "wind", "version": "2.0.0"}))
        zf.writestr("plugins/tide/plugin.json", json.dumps({"name": "tide", "version": "1.0.0"}))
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

    monkeypatch.setattr(
        plugin_fetch,
        "pin_public_url",
        create_autospec(plugin_fetch.pin_public_url, side_effect=_ok_pin),
    )
    monkeypatch.setattr(
        plugin_fetch,
        "pinned_stream_client",
        create_autospec(plugin_fetch.pinned_stream_client, side_effect=_ok_stream_client),
    )

    dc_snapshot.set_active_snapshot(
        dc_snapshot.build_snapshot(12, {"PLUGIN_MARKETPLACE_URL": cur_archive_signed})
    )

    legacy_plugin_row = {
        "name": "wind",
        "version": "1.0.0",
        "manifest": {"description": "Legacy wind plugin"},
        "source_type": "git",
        "source_ref": legacy_stored_ref,
        "content_hash": "0" * 64,  # older tree hash -> update_available=True
        "enabled": True,
    }

    # 1. Public PluginInfo projection strips query and fragment from legacy source_ref
    info = plugin_row_to_info(legacy_plugin_row)
    assert info.source_ref == "https://cdn.example.com/private/catalog.tar.gz"
    assert old_sig not in info.model_dump_json()
    assert cur_sig not in info.model_dump_json()
    assert "?" not in (info.source_ref or "")
    assert "#" not in (info.source_ref or "")

    # 2. Marketplace GET recognizes the legacy installed plugin and marks update_available,
    #    while not recognizing a different subdir ("tide") and leaking zero signatures.
    monkeypatch.setattr(
        mp_api,
        "list_plugins",
        create_autospec(mp_api.list_plugins, return_value=[legacy_plugin_row]),
    )
    monkeypatch.setattr(
        mp_api,
        "source_icon_urls",
        create_autospec(mp_api.source_icon_urls, return_value={}),
    )
    mp_resp = await mp_api.get_marketplace(user_id="user-1")
    by_name = {e.name: e for e in mp_resp.entries}
    assert by_name["wind"].installed is True
    assert by_name["wind"].plugin == "wind"
    assert by_name["wind"].update_available is True
    assert by_name["tide"].installed is False
    mp_json = mp_resp.model_dump_json()
    assert old_sig not in mp_json
    assert cur_sig not in mp_json

    # 3. Catalog-driven update passes clean entry.source_url: matches legacy stored ref,
    #    downloads with server's CURRENT signed URL, preserves subdir, and drops signature.
    fetched_urls.clear()
    updated_from_catalog = await plugin_source.resolve_update_source(
        legacy_stored_ref, by_name["wind"].source_url
    )
    assert updated_from_catalog.raw == archive_bytes
    assert updated_from_catalog.subdir == "plugins/wind"
    assert updated_from_catalog.source_ref == "https://cdn.example.com/private/catalog.tar.gz#subdir=plugins/wind"
    assert old_sig not in (updated_from_catalog.source_ref or "")
    assert cur_sig not in (updated_from_catalog.source_ref or "")
    assert fetched_urls == [cur_archive_signed]

    # 4. Updating with a DIFFERENT subdir from the same archive is still refused
    with pytest.raises(PluginRefused) as refused_exc:
        await plugin_source.resolve_update_source(
            legacy_stored_ref, by_name["tide"].source_url
        )
    assert refused_exc.value.code == "plugin_source_mismatch"

    # 5. Direct update without source_url canonicalizes legacy stored ref and uses server's CURRENT signed URL
    fetched_urls.clear()
    updated_direct = await plugin_source.resolve_update_source(legacy_stored_ref, None)
    assert updated_direct.raw == archive_bytes
    assert updated_direct.subdir == "plugins/wind"
    assert updated_direct.source_ref == "https://cdn.example.com/private/catalog.tar.gz#subdir=plugins/wind"
    assert old_sig not in (updated_direct.source_ref or "")
    assert cur_sig not in (updated_direct.source_ref or "")
    assert fetched_urls == [cur_archive_signed]


@pytest.mark.asyncio
async def test_fetch_plugin_source_strips_unencoded_comma_location_in_real_http11_debug_logs(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Real HTTP/1.1 transport (httpcore2.AsyncConnectionPool + AsyncHTTPTransport) at DEBUG level
    strips the entire Location response header query & fragment even when unencoded commas or quotes
    appear inside the redirect URL."""
    import httpcore2
    import httpx2

    from src.config import logging_config
    from src.dalton.deployment_credentials.http_log_filter import (
        HTTP_CLIENT_LOGGER_NAMES,
        install_http_log_sanitizers,
    )

    hop0_p1 = "HOP0_SIG_HEAD_111"
    hop0_p2 = "HOP0_SIG_TAIL_222"
    hop0_frag = "HOP0_FRAG_333"
    redir_p1 = "REDIR_SIG_HEAD_444"
    redir_p2 = "REDIR_SIG_AFTER_COMMA_555"
    redir_tok = "REDIR_SECRET_TOKEN_666"
    redir_frag1 = "REDIR_FRAG_A_777"
    redir_frag2 = "REDIR_FRAG_B_888"

    raw_responses = [
        (
            b"HTTP/1.1 302 Found\r\n"
            b"Location: https://storage.example.com/signed/bundle.tar.gz"
            + f"?X-Amz-Signature={redir_p1},{redir_p2}&token={redir_tok}#{redir_frag1},{redir_frag2}".encode()
            + b"\r\nContent-Length: 0\r\n\r\n"
        ),
        (
            b"HTTP/1.1 302 Found\r\n"
            b"Location: https://mirror.example.com/signed/final.tar.gz"
            + f"?sig=a'b,{redir_p2}&token={redir_tok}#{redir_frag2}".encode()
            + b"\r\nContent-Length: 0\r\n\r\n"
        ),
        b"HTTP/1.1 200 OK\r\nContent-Length: 16\r\n\r\nPK\x03\x04real-http11!",
    ]

    class _MemoryHTTP11Stream(httpcore2.AsyncNetworkStream):
        def __init__(self, payload: bytes) -> None:
            self._chunks = [payload]

        async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            _ = (max_bytes, timeout)
            return self._chunks.pop(0) if self._chunks else b""

        async def write(self, buffer: bytes, timeout: float | None = None) -> None:
            _ = (buffer, timeout)

        async def aclose(self) -> None:
            return None

        async def start_tls(
            self,
            ssl_context: Any,
            server_hostname: str | None = None,
            timeout: float | None = None,
        ) -> httpcore2.AsyncNetworkStream:
            _ = (ssl_context, server_hostname, timeout)
            return self

        def get_extra_info(self, info: str) -> Any:
            _ = info
            return None

    class _MemoryNetworkBackend(httpcore2.AsyncNetworkBackend):
        async def connect_tcp(
            self,
            host: str,
            port: int,
            timeout: float | None = None,
            local_address: str | None = None,
            socket_options: Any = None,
        ) -> httpcore2.AsyncNetworkStream:
            _ = (host, port, timeout, local_address, socket_options)
            return _MemoryHTTP11Stream(raw_responses.pop(0))

    async def _fake_pin(url: str) -> str:
        return url

    def _real_http11_client(target: Any, *, max_bytes: int) -> httpx2.AsyncClient:
        _ = (target, max_bytes)
        transport = httpx2.AsyncHTTPTransport()
        transport._pool = httpcore2.AsyncConnectionPool(
            network_backend=_MemoryNetworkBackend(),
        )
        return httpx2.AsyncClient(
            transport=transport,
            follow_redirects=False,
            trust_env=False,
        )

    monkeypatch.setattr(
        plugin_fetch,
        "pin_public_url",
        create_autospec(plugin_fetch.pin_public_url, side_effect=_fake_pin),
    )
    monkeypatch.setattr(
        plugin_fetch,
        "pinned_stream_client",
        create_autospec(plugin_fetch.pinned_stream_client, side_effect=_real_http11_client),
    )
    monkeypatch.setattr(
        logging_config,
        "get_module_log_levels",
        create_autospec(
            logging_config.get_module_log_levels,
            return_value={"httpx2": "INFO", "httpcore2": "DEBUG", "httpcore2.http11": "DEBUG"},
        ),
    )
    logging_config.configure_logging(force=True)
    root_logger = logging.getLogger()
    if caplog.handler not in root_logger.handlers:
        root_logger.addHandler(caplog.handler)
    install_http_log_sanitizers()
    for logger_name in HTTP_CLIENT_LOGGER_NAMES:
        assert logging.getLogger(logger_name).filters

    signed_hop0 = (
        "https://cdn.example.com/hop0/catalog.tar.gz"
        f"?X-Amz-Signature={hop0_p1},{hop0_p2}#{hop0_frag}"
    )
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        raw_out, _subdir = await plugin_fetch.fetch_plugin_source(
            signed_hop0,
            listed=True,
            marketplace=dc_snapshot.MarketplaceCredentialSnapshot(
                revision=15, url=signed_hop0, token=""
            ),
        )

    assert raw_out == b"PK\x03\x04real-http11!"
    http11_lines = [r.getMessage() for r in caplog.records if r.name == "httpcore2.http11"]
    assert any(
        "receive_response_headers.complete" in line
        and "https://storage.example.com/signed/bundle.tar.gz" in line
        for line in http11_lines
    )
    assert any(
        "receive_response_headers.complete" in line
        and "https://mirror.example.com/signed/final.tar.gz" in line
        for line in http11_lines
    )
    for forbidden in (
        hop0_p1,
        hop0_p2,
        hop0_frag,
        redir_p1,
        redir_p2,
        redir_tok,
        redir_frag1,
        redir_frag2,
        "X-Amz-Signature",
        "token=",
    ):
        assert forbidden not in caplog.text


@pytest.mark.asyncio
async def test_direct_archive_query_selector_projects_do_not_collide_on_update_or_matching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two direct-link archive projects sharing host, path, and plugin subdir but distinguished
    only by query parameter must not compare equal or pass update validation, while public
    PluginInfo responses remain sanitized."""
    import io
    import json
    import zipfile

    from src.server.models.plugin import plugin_row_to_info
    from src.server.services.plugins.errors import PluginRefused

    url_alpha = "https://artifacts.example.com/download.tar.gz?project=alpha#subdir=plugins/shared"
    url_beta = "https://artifacts.example.com/download.tar.gz?project=beta#subdir=plugins/shared"

    # 1. Ordinary direct-link archives retain query params in package_site()
    dc_snapshot.set_active_snapshot(dc_snapshot.build_snapshot(1, {}))
    site_alpha = plugin_fetch.package_site(url_alpha)
    site_beta = plugin_fetch.package_site(url_beta)
    assert site_alpha is not None and site_beta is not None
    assert site_alpha.place != site_beta.place

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "marketplace.json",
            json.dumps(
                {
                    "name": "alpha-catalog",
                    "plugins": [{"name": "shared", "source": "./plugins/shared"}],
                }
            ),
        )
        zf.writestr("plugins/shared/plugin.json", json.dumps({"name": "shared", "version": "1.0.0"}))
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

    monkeypatch.setattr(
        plugin_fetch,
        "pin_public_url",
        create_autospec(plugin_fetch.pin_public_url, side_effect=_ok_pin),
    )
    monkeypatch.setattr(
        plugin_fetch,
        "pinned_stream_client",
        create_autospec(plugin_fetch.pinned_stream_client, side_effect=_ok_stream_client),
    )

    # 2. Updating a plugin installed from project=alpha with project=beta is refused (zero fetches)
    with pytest.raises(PluginRefused) as refused_exc:
        await plugin_source.resolve_update_source(url_alpha, url_beta)
    assert refused_exc.value.code == "plugin_source_mismatch"
    assert fetched_urls == []

    # 3. Updating project=alpha with the same project=alpha URL succeeds and fetches the full query URL
    same_updated = await plugin_source.resolve_update_source(url_alpha, url_alpha)
    assert same_updated.raw == archive_bytes
    assert same_updated.subdir == "plugins/shared"
    assert fetched_urls == ["https://artifacts.example.com/download.tar.gz?project=alpha"]

    # 4. Even when project=alpha IS configured as the active marketplace catalog archive,
    #    a plugin installed from project=beta must NOT match or update against project=alpha's catalog!
    fetched_urls.clear()
    catalog_alpha_signed = (
        "https://artifacts.example.com/download.tar.gz?project=alpha&X-Amz-Signature=ALPHA_SIG_999"
    )
    dc_snapshot.set_active_snapshot(
        dc_snapshot.build_snapshot(2, {"PLUGIN_MARKETPLACE_URL": catalog_alpha_signed})
    )
    catalog_alpha = await plugin_marketplace.load_marketplace()
    assert catalog_alpha is not None
    clean_entry_url = catalog_alpha.entries[0].source_url
    assert clean_entry_url == "https://artifacts.example.com/download.tar.gz#subdir=plugins/shared"

    beta_row = {
        "name": "shared",
        "version": "1.0.0",
        "manifest": {"description": "Beta shared plugin"},
        "source_type": "git",
        "source_ref": url_beta,
        "content_hash": "0" * 64,
        "enabled": True,
    }
    assert plugin_marketplace.installed_from(catalog_alpha, [beta_row]) == {}

    fetched_urls.clear()
    with pytest.raises(PluginRefused) as catalog_refused:
        await plugin_source.resolve_update_source(url_beta, clean_entry_url)
    assert catalog_refused.value.code == "plugin_source_mismatch"
    assert fetched_urls == []

    # 5. Public PluginInfo projection continues to strip query and fragment
    info = plugin_row_to_info(beta_row)
    assert info.source_ref == "https://artifacts.example.com/download.tar.gz"
    assert "project=beta" not in info.model_dump_json()
    assert "?" not in (info.source_ref or "")
    assert "#" not in (info.source_ref or "")
