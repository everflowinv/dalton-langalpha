"""Regression tests verifying event-loop offloading for blocking DNS, file reads,
and FMP httpx client init."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest


# ---------------------------------------------------------------------------
# 1. DNS getaddrinfo (already off-loop across async paths)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dns_async_paths_offload_getaddrinfo_off_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every async DNS helper runs socket.getaddrinfo off the event loop thread."""
    from src.dalton.services.team_model_catalog import transport as catalog_transport
    from src.server.utils import egress_guard
    from src.tools.web.inhouse import guard as inhouse_guard

    loop_tid = threading.get_ident()
    observed: list[tuple[str, int]] = []

    def _fake_getaddrinfo(host: str, port: Any, *args: Any, **kwargs: Any):
        observed.append((host, threading.get_ident()))
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port or 443))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    monkeypatch.setattr(catalog_transport, "get_fake_ip_networks", lambda: ())
    monkeypatch.setattr(inhouse_guard, "_is_fake_ip", lambda _addr: False)

    ips1 = await catalog_transport.preflight_catalog_variant_url("https://api.example.test/v1")
    _, ips2 = await catalog_transport._resolve_verified_ips_async("api2.example.test")
    ok = await inhouse_guard.host_passes_guard("web.example.test")
    ips3 = await egress_guard.resolve_public_ips("egress.example.test")

    assert ips1 == ["93.184.216.34"]
    assert ips2 == ["93.184.216.34"]
    assert ok is True
    assert ips3 == ["93.184.216.34"]
    assert [h for h, _ in observed] == [
        "api.example.test",
        "api2.example.test",
        "web.example.test",
        "egress.example.test",
    ]
    assert all(tid != loop_tid for _, tid in observed)


# ---------------------------------------------------------------------------
# 2. FMPClient._get_client (httpx.AsyncClient SSL/CA init off-loop + lock)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fmp_client_get_client_runs_off_event_loop_and_handles_retire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FMPClient._get_client serializes cold-start init off the event loop and closes if retired mid-init."""
    from src.data_client.fmp.fmp_client import FMPClient

    loop_tid = threading.get_ident()
    init_tids: list[int] = []
    closed_clients: list[Any] = []
    ctor_entered = threading.Event()
    release_ctor = threading.Event()

    class _DummyAsyncClient:
        def __init__(self, **kwargs: Any) -> None:
            init_tids.append(threading.get_ident())
            ctor_entered.set()
            release_ctor.wait(timeout=5.0)
            self.kwargs = kwargs
            self.is_closed = False

        async def aclose(self) -> None:
            self.is_closed = True
            closed_clients.append(self)

    monkeypatch.setattr(httpx, "AsyncClient", _DummyAsyncClient)

    fmp = FMPClient(api_key="test-key-123")
    t1 = asyncio.create_task(fmp._get_client())
    await asyncio.to_thread(ctor_entered.wait, 5.0)
    t2 = asyncio.create_task(fmp._get_client())
    t3 = asyncio.create_task(fmp._get_client())
    await asyncio.sleep(0)
    release_ctor.set()
    c1, c2, c3 = await asyncio.gather(t1, t2, t3)
    assert c1 is fmp._client and c2 is c1 and c3 is c1
    assert len(init_tids) == 1
    assert init_tids[0] != loop_tid
    assert closed_clients == []
    await fmp.close()
    assert len(closed_clients) == 1

    # Retired while constructing client with no in-flight calls -> closed immediately, not stored
    init_tids.clear()
    closed_clients.clear()
    fmp2 = FMPClient(api_key="test-key-456")

    def _retiring_ctor(**kwargs: Any) -> _DummyAsyncClient:
        fmp2._retired = True
        return _DummyAsyncClient(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", _retiring_ctor)
    orphan = await fmp2._get_client()
    assert orphan.is_closed is True
    assert fmp2._client is None
    assert len(init_tids) == 1 and init_tids[0] != loop_tid


# ---------------------------------------------------------------------------
# 3. Path.read_bytes offloaded across async paths
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_http_model_audit_backend_read_bytes_runs_off_event_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.tools.model_audit_tools import _backend_read_bytes

    payload = b"PK\x03\x04fake-workbook-bytes"
    target = tmp_path / "model.xlsx"
    target.write_bytes(payload)

    loop_tid = threading.get_ident()
    read_tids: list[int] = []
    orig_read_bytes = Path.read_bytes

    def _spy_read_bytes(self: Path) -> bytes:
        if self == target:
            read_tids.append(threading.get_ident())
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _spy_read_bytes)

    backend = SimpleNamespace(workspace_dir=str(tmp_path))
    got = await _backend_read_bytes(backend, "model.xlsx")
    assert got == payload
    assert read_tids and all(tid != loop_tid for tid in read_tids)


@pytest.mark.asyncio
async def test_http_federated_wiki_read_image_runs_off_event_loop() -> None:
    from src.dalton.research_host.federated import FederatedResearchConnector

    loop_tid = threading.get_ident()
    seen_tids: list[int] = []

    class _FakeWikiStore:
        def read_image(self, doc_str: str, **kwargs: Any) -> tuple[int, dict[str, Any]]:
            seen_tids.append(threading.get_ident())
            return 200, {"ok": True, "document": doc_str}

    router = FederatedResearchConnector.__new__(FederatedResearchConnector)
    router.wiki_store = _FakeWikiStore()
    router.registry = SimpleNamespace()

    res = await router._handle_read("image:img-1", {}, active_caps=frozenset())
    assert res == {"ok": True, "document": "image:img-1"}
    assert len(seen_tids) == 1 and seen_tids[0] != loop_tid


@pytest.mark.asyncio
async def test_http_model_references_bundled_reads_off_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.services import model_references
    from src.dalton.services.team_model_catalog import service as catalog_service

    loop_tid = threading.get_ident()
    seen_tids: list[int] = []

    def _spy_bundled(refs: dict[str, list[str]]) -> None:
        seen_tids.append(threading.get_ident())
        refs.setdefault("gpt-test", []).append("plugin_subagent:demo")

    class _EmptyCursor:
        async def __aenter__(self) -> "_EmptyCursor":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def execute(self, *_a: Any, **_kw: Any) -> None:
            return None

        async def fetchall(self) -> list[Any]:
            return []

    class _EmptyConn:
        def cursor(self, **_kw: Any) -> _EmptyCursor:
            return _EmptyCursor()

    @asynccontextmanager
    async def _fake_conn(_conn: Any = None):
        yield _EmptyConn()

    monkeypatch.setattr(model_references, "_bundled_agent_model_refs", _spy_bundled)
    monkeypatch.setattr(model_references, "get_db_connection", _fake_conn)
    monkeypatch.setattr(model_references, "agent_config_refs", lambda: {})
    monkeypatch.setattr(model_references, "dalton_settings_refs", lambda: {})
    monkeypatch.setattr(catalog_service, "get_db_connection", _fake_conn)

    refs = await model_references.plugin_subagent_refs()
    assert refs == {"gpt-test": ["plugin_subagent:demo"]}

    classified = await catalog_service.collect_classified_model_references({"gpt-test"})
    assert classified["bundled_plugin_subagents"] == {"gpt-test": ["plugin_subagent:demo"]}
    assert len(seen_tids) == 2 and all(tid != loop_tid for tid in seen_tids)


@pytest.mark.asyncio
async def test_http_consistent_backup_summary_read_bytes_runs_off_event_loop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton import consistent_backup as cb

    summary_file = tmp_path / "summary.json"
    summary_file.write_text(
        json.dumps(
            {
                "archive_path": str(tmp_path / "asr.tar.zst"),
                "size_bytes": 42,
                "sha256": "a" * 64,
                "included_job_ids": ["j1"],
            }
        ),
        encoding="utf-8",
    )

    loop_tid = threading.get_ident()
    read_tids: list[int] = []
    orig_read_bytes = Path.read_bytes

    def _spy_read_bytes(self: Path) -> bytes:
        if self == summary_file:
            read_tids.append(threading.get_ident())
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _spy_read_bytes)

    fake_popen = SimpleNamespace(poll=lambda: 0, stdout=None, stderr=None)
    proc = cb.AsrArchiveProcess(
        popen=fake_popen,  # type: ignore[arg-type]
        ids_path=tmp_path / "ids.json",
        output_path=tmp_path / "asr.tar.zst",
        summary_path=summary_file,
    )
    res = await cb.wait_asr_archive_finished(proc, deadline=time.monotonic() + 10.0)
    assert res.size_bytes == 42
    assert read_tids and all(tid != loop_tid for tid in read_tids)


@pytest.mark.asyncio
async def test_http_sandbox_assets_manifest_and_transfer_offload_read_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.ptc_agent.core.sandbox import assets
    from src.server.services import home_handback_transfer
    from src.server.services.persistence import transfer

    loop_tid = threading.get_ident()

    # 1) transfer._upload_runtime offloads _TRANSFER_RUNTIME_SOURCE.read_bytes
    runtime_file = tmp_path / "wsfiles_transfer_runtime.py"
    runtime_file.write_bytes(b"print('runtime')\n")
    read_tids: list[int] = []
    orig_read_bytes = Path.read_bytes

    def _spy_read_bytes(self: Path) -> bytes:
        if self == runtime_file or self.name == "listing":
            read_tids.append(threading.get_ident())
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _spy_read_bytes)
    monkeypatch.setattr(transfer, "_TRANSFER_RUNTIME_SOURCE", runtime_file)

    uploaded: list[tuple[bytes, str]] = []

    class _FakeSandbox:
        working_dir = "/workspace"
        runtime = SimpleNamespace(upload_file=object())

        async def _runtime_call(self, _fn: Any, data: bytes, path: str, **_kw: Any) -> None:
            uploaded.append((data, path))

    await transfer._upload_runtime(_FakeSandbox())
    assert uploaded and uploaded[0][0] == b"print('runtime')\n"
    assert len(read_tids) == 1 and read_tids[0] != loop_tid

    # 2) home_handback_transfer._copy offloads listing_file.read_bytes()
    read_tids.clear()

    async def _fake_folder_of(_m: Any, _sid: str, _uid: str) -> tuple[Any, str]:
        return SimpleNamespace(exec=AsyncMock(return_value=SimpleNamespace(exit_code=0, stdout="", stderr=""))), "/cloud"

    async def _fake_run(_rt: Any, _cmd: str) -> None:
        return None

    async def _fake_download(_rt: Any, _remote: str, local: Path, _cap: int) -> None:
        local.write_bytes(b"")

    monkeypatch.setattr(home_handback_transfer, "_folder_of", _fake_folder_of)
    monkeypatch.setattr(home_handback_transfer, "_run", _fake_run)
    monkeypatch.setattr(home_handback_transfer, "_download", _fake_download)

    moved = await home_handback_transfer._copy(
        manager=None,
        user_id="u1",
        handed_back={},
        home_runtime=None,
        home_dir="/home",
        stage="stage",
        base="base",
        day="2026-12-02",
        token="tok1",
        stand_in_id="c1",
    )
    assert moved.carried == {}
    assert len(read_tids) == 1 and read_tids[0] != loop_tid

    # 3) assets._compute_sandbox_manifest offloads _sha256_file
    sha_tids: list[int] = []
    dummy_py = tmp_path / "dummy_mcp.py"
    dummy_py.write_bytes(b"pass\n")

    def _spy_sha256(p: Path) -> str:
        sha_tids.append(threading.get_ident())
        return "0" * 64

    monkeypatch.setattr(assets, "_sha256_file", _spy_sha256)
    monkeypatch.setattr(assets, "_resolve_local_path", lambda _p, _d: str(dummy_py))
    monkeypatch.setattr(assets, "_internal_package_files", lambda _s, _c: [(dummy_py, Path("a.py"))])
    monkeypatch.setattr(assets, "_compute_builtin_remote_config_hash", lambda _sb: "")

    fake_server = SimpleNamespace(
        enabled=True,
        transport="stdio",
        command="uv",
        args=["run", "python", "mcp_servers/dummy_mcp.py"],
    )
    fake_sb = SimpleNamespace(
        config=SimpleNamespace(config_file_dir=tmp_path),
        provider=object(),
        _builtin_servers=lambda: [fake_server],
        _compute_tool_schema_hash=lambda: "schema-h",
        _compute_user_mcp_config_hash=lambda: "",
    )
    manifest = await assets._compute_sandbox_manifest(fake_sb)
    assert "mcp_servers" in manifest["modules"]
    assert sha_tids and all(tid != loop_tid for tid in sha_tids)
