"""Unit tests for short-observation `/admin/health` sampling and `check_bridge.sh` research-host URL normalization."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import http.client
from io import BytesIO
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
import urllib.error
import urllib.request
from unittest.mock import create_autospec

import pytest

from scripts.dalton.ops.prod import export_ops_status as ops_status_mod
from scripts.dalton.research_runtime import legacy_shared

REPO_ROOT = Path(__file__).resolve().parents[3]

# Fake `launchctl`: only the legacy researchdata-bridge is loaded (check_bridge.sh runs its :8960 checks).
_FAKE_LAUNCHCTL_BRIDGE_LOADED = "#!/bin/sh\ncase \"$*\" in *com.dalton.researchdata-bridge*) exit 0;; esac\nexit 113\n"
CHECK_BRIDGE_SH = REPO_ROOT / "scripts" / "dalton" / "check_bridge.sh"


def _make_http_response(status: int, payload: dict[str, Any]) -> Any:
    raw = json.dumps(payload).encode("utf-8")
    resp = create_autospec(http.client.HTTPResponse, instance=True)
    resp.status = status
    resp.headers = {}
    resp.read.return_value = raw
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = None
    return resp


def _full_research_host_health(boot_id: str = "rh-boot-1") -> dict[str, Any]:
    return {
        "ok": True,
        "status": "ok",
        "boot_id": boot_id,
        "draining": False,
        "connector_metrics": {
            "alphaengine": {"requests": 2, "ok": 2, "errors": 0, "timeouts": 0},
        },
        "ingest_metrics": {
            "wiki": {"requests": 0, "ok": 0, "errors": 0, "timeouts": 0},
        },
    }


def _slim_research_host_health() -> dict[str, Any]:
    return {
        "ok": True,
        "status": "ok",
        "draining": False,
    }


def _legacy_bridge_health(boot_id: str = "lb-boot-1") -> dict[str, Any]:
    return {
        "ok": True,
        "status": "ok",
        "boot_id": boot_id,
        "draining": False,
        "bridge_mcp_mode": "forward_migrated",
        "route_metrics": {
            "alphaengine": {"real": 0, "real_ok": 0, "failures": 0, "timeouts": 0},
        },
        "legacy_forwarded_calls_by_route": {},
        "legacy_forwarded_ingests_by_target": {},
    }


def test_short_observation_sampling_uses_admin_health_when_healthz_is_slim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When `:8951/healthz` is slim public payload and `:8951/admin/health` has full counters,
    `sample_short_observation_metrics` reads `/admin/health` with the resolved admin token
    and marks the sample live while keeping `:8960/healthz` unchanged."""
    rh_env = tmp_path / "research-host.env"
    rh_env.write_text("DALTON_RESEARCH_ADMIN_TOKEN=rh-secret-admin-token\n", encoding="utf-8")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_ENV_FILE", str(rh_env))
    monkeypatch.delenv("DALTON_RESEARCH_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("CURL_BIN", raising=False)
    monkeypatch.setattr(
        ops_status_mod,
        "_repo_root_default",
        create_autospec(ops_status_mod._repo_root_default, return_value=tmp_path),
    )

    seen_admin_calls: list[tuple[str, str | None]] = []
    seen_bridge_urls: list[str] = []

    def _fetch_side_effect(
        url: str, timeout_s: float = 3.0, *, bearer_token: str | None = None
    ) -> tuple[int | None, dict[str, Any] | None]:
        if url == "http://127.0.0.1:8951/admin/health":
            auth = f"Bearer {bearer_token}" if bearer_token else None
            seen_admin_calls.append((url, auth))
            if auth != "Bearer rh-secret-admin-token":
                return 401, {"ok": False, "status": "unauthorized"}
            return 200, _full_research_host_health()
        if url == "http://127.0.0.1:8951/healthz":
            return 200, _slim_research_host_health()
        seen_bridge_urls.append(url)
        assert url == "http://127.0.0.1:8960/healthz"
        assert bearer_token is None
        return 200, _legacy_bridge_health()

    fetch_stub = create_autospec(ops_status_mod._fetch_health_json, side_effect=_fetch_side_effect)
    monkeypatch.setattr(ops_status_mod, "_fetch_health_json", fetch_stub)

    obs_file = tmp_path / "short_observation_metrics.json"
    stdio_file = tmp_path / "public_stdio_metrics.json"
    t0 = datetime(2026, 12, 5, 1, 0, 0, tzinfo=timezone.utc)

    # 1. Default URL (`/admin/health`) opens live baseline
    st0 = ops_status_mod.sample_short_observation_metrics(
        obs_file,
        public_stdio_metrics_path=stdio_file,
        now=t0,
    )
    assert st0["t_metrics_live"] == t0.isoformat()
    assert st0["last_sample_valid"] is True
    assert st0["services"]["research_host_8951"]["http_200_samples"] == 1
    assert st0["services"]["research_host_8951"]["last_error_reason"] is None
    assert st0["services"]["legacy_bridge_8960"]["http_200_samples"] == 1
    assert seen_admin_calls == [
        ("http://127.0.0.1:8951/admin/health", "Bearer rh-secret-admin-token"),
    ]
    assert seen_bridge_urls == ["http://127.0.0.1:8960/healthz"]

    # 2. Even if caller passes legacy `/healthz` URL, research-host path still reads `/admin/health`
    t1 = t0 + timedelta(seconds=60)
    st1 = ops_status_mod.sample_short_observation_metrics(
        obs_file,
        research_host_health_url="http://127.0.0.1:8951/healthz",
        public_stdio_metrics_path=stdio_file,
        now=t1,
    )
    assert st1["last_sample_valid"] is True
    assert st1["effective_observation_seconds"] == pytest.approx(60.0)
    assert st1["services"]["research_host_8951"]["http_200_samples"] == 2
    assert st1["services"]["research_host_8951"]["last_error_reason"] is None
    assert seen_admin_calls[-1] == (
        "http://127.0.0.1:8951/admin/health",
        "Bearer rh-secret-admin-token",
    )


def test_short_observation_sampling_missing_admin_token_marks_not_live_with_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When `DALTON_RESEARCH_ADMIN_TOKEN` cannot be resolved, sampling marks research host
    not live and records `missing_admin_token` in service state and unobserved windows."""
    monkeypatch.setenv("DALTON_RESEARCH_HOST_ENV_FILE", str(tmp_path / "missing-research-host.env"))
    monkeypatch.delenv("DALTON_RESEARCH_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("CURL_BIN", raising=False)
    monkeypatch.setattr(
        ops_status_mod,
        "_repo_root_default",
        create_autospec(ops_status_mod._repo_root_default, return_value=tmp_path),
    )

    def _bridge_only(
        url: str, timeout_s: float = 3.0, *, bearer_token: str | None = None
    ) -> tuple[int | None, dict[str, Any] | None]:
        assert "/admin/health" not in url, "research host must not be fetched without an admin token"
        return 200, _legacy_bridge_health()

    bridge_fetch_stub = create_autospec(ops_status_mod._fetch_health_json, side_effect=_bridge_only)
    monkeypatch.setattr(ops_status_mod, "_fetch_health_json", bridge_fetch_stub)

    # Case 1: Pre-live sample without admin token
    obs_pre = tmp_path / "short_obs_pre.json"
    stdio_file = tmp_path / "public_stdio_metrics.json"
    t0 = datetime(2026, 12, 5, 2, 0, 0, tzinfo=timezone.utc)
    st_pre = ops_status_mod.sample_short_observation_metrics(
        obs_pre,
        public_stdio_metrics_path=stdio_file,
        now=t0,
    )
    assert st_pre["t_metrics_live"] is None
    assert st_pre["last_sample_valid"] is False
    assert st_pre["services"]["research_host_8951"]["non_200_samples"] == 1
    assert st_pre["services"]["research_host_8951"]["last_error_reason"] == "missing_admin_token"

    # Case 2: Already-live state loses admin token on next sample -> records reason in unobserved_windows too
    obs_live = tmp_path / "short_obs_live.json"
    live_state = ops_status_mod.update_short_observation_state(
        None,
        research_host_status=200,
        research_host_health=_full_research_host_health(),
        legacy_bridge_status=200,
        legacy_bridge_health=_legacy_bridge_health(),
        now=t0,
    )
    obs_live.write_text(json.dumps(live_state), encoding="utf-8")

    t1 = t0 + timedelta(seconds=60)
    st_drop = ops_status_mod.sample_short_observation_metrics(
        obs_live,
        public_stdio_metrics_path=stdio_file,
        now=t1,
    )
    assert st_drop["last_sample_valid"] is False
    assert st_drop["services"]["research_host_8951"]["last_error_reason"] == "missing_admin_token"
    assert st_drop["unobserved_windows"][-1]["reason"] == "service_not_live:missing_admin_token"


def test_normalize_research_host_url_shared_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`legacy_shared.normalize_research_host_url` maps `host.docker.internal` / `{HOST_IP}`
    to `127.0.0.1` on the host, preserves Docker hosts inside a container, and is shared with
    `researchdata_bridge` without duplication."""
    from scripts.dalton import researchdata_bridge

    assert researchdata_bridge._normalize_research_host_url.__name__ == "normalize_research_host_url"
    assert (
        Path(researchdata_bridge._normalize_research_host_url.__code__.co_filename).resolve()
        == Path(legacy_shared.__file__).resolve()
    )

    exists_stub = create_autospec(os.path.exists, return_value=False)
    monkeypatch.setattr(os.path, "exists", exists_stub)
    assert (
        legacy_shared.normalize_research_host_url("http://host.docker.internal:8951")
        == "http://127.0.0.1:8951"
    )
    assert (
        legacy_shared.normalize_research_host_url("http://HOST.DOCKER.INTERNAL:8951/")
        == "http://127.0.0.1:8951"
    )
    assert (
        legacy_shared.normalize_research_host_url("http://{HOST_IP}:8951/")
        == "http://127.0.0.1:8951"
    )
    assert legacy_shared.normalize_research_host_url("${DALTON_RESEARCH_HOST_URL}") == ""
    assert (
        legacy_shared.normalize_research_host_url("http://127.0.0.1:8951/")
        == "http://127.0.0.1:8951"
    )

    exists_stub.return_value = True
    assert (
        legacy_shared.normalize_research_host_url("http://host.docker.internal:8951")
        == "http://host.docker.internal:8951"
    )
    assert (
        legacy_shared.normalize_research_host_url("http://{HOST_IP}:8951")
        == "http://host.docker.internal:8951"
    )


def test_check_bridge_sh_normalizes_research_host_url_off_docker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`check_bridge.sh` normalizes `DALTON_RESEARCH_HOST_URL=http://host.docker.internal:8951`
    to `http://127.0.0.1:8951` when running on the host."""
    sh_text = CHECK_BRIDGE_SH.read_text(encoding="utf-8")
    match = re.search(r"<<'PY'\n(.*?)\nPY\s*$", sh_text, re.DOTALL)
    assert match is not None, "Embedded Python block not found in check_bridge.sh"
    py_code = match.group(1)

    case_dir = tmp_path / "repo"
    case_dir.mkdir()
    (case_dir / ".env").write_text(
        "APP_ENV=dalton\n"
        "DALTON_BATCH4_CONNECTORS_ENABLED=true\n"
        "DALTON_BRIDGE_MCP_MODE=forward_migrated\n"
        "DALTON_RESEARCH_HOST_URL=http://host.docker.internal:8951\n",
        encoding="utf-8",
    )
    bridge_env = tmp_path / "bridge.env"
    bridge_env.write_text(
        "DALTON_BRIDGE_TOKEN=test-b-tok\n"
        "DALTON_BRIDGE_ADMIN_TOKEN=test-b-adm\n",
        encoding="utf-8",
    )
    host_env = tmp_path / "host.env"
    host_env.write_text(
        "DALTON_RESEARCH_HOST_TOKEN=test-rh-tok\n"
        "DALTON_RESEARCH_ADMIN_TOKEN=test-rh-adm\n",
        encoding="utf-8",
    )

    real_exists = os.path.exists

    def _exists_outside_docker(path: Any) -> bool:
        if str(path) == "/.dockerenv":
            return False
        return real_exists(path)

    monkeypatch.setattr(
        os.path,
        "exists",
        create_autospec(os.path.exists, side_effect=_exists_outside_docker),
    )
    monkeypatch.delenv("DALTON_RESEARCH_HOST_URL", raising=False)
    monkeypatch.delenv("DALTON_BATCH4_CONNECTORS_ENABLED", raising=False)
    monkeypatch.delenv("DALTON_BRIDGE_MCP_MODE", raising=False)

    seen_urls: list[str] = []

    def _urlopen_side_effect(req: Any, timeout: float = 10.0) -> Any:
        url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
        seen_urls.append(url)
        assert "host.docker.internal" not in url, f"Unnormalized research host URL reached urlopen: {url}"
        if url.endswith("/mcp/invalid-token-probe"):
            raise urllib.error.HTTPError(url, 401, "Unauthorized", {}, BytesIO(b'{"error":"Unauthorized"}'))
        if url == "http://127.0.0.1:8960/healthz":
            return _make_http_response(200, {"ok": True, "server_version": "test", "mcp_mode": "forward_migrated"})
        if url == "http://127.0.0.1:8951/healthz":
            return _make_http_response(200, {"ok": True, "draining": False})
        if url.endswith("/ingest/wiki") or url.endswith("/ingest/sales-notes") or url.endswith("/wiki/ingest") or url.endswith("/sales-notes/ingest"):
            return _make_http_response(200, {"ok": True, "status": "preview", "dry_run": True})
        body = json.loads((req.data or b"{}").decode("utf-8"))
        method = body.get("method")
        if method == "tools/list":
            return _make_http_response(
                200,
                {
                    "jsonrpc": "2.0",
                    "id": body.get("id", 1),
                    "result": {
                        "tools": [
                            {"name": "research", "inputSchema": {"properties": {"route": {"enum": ["alphaengine"]}}}},
                            {"name": "finance", "inputSchema": {"properties": {"route": {"enum": ["estimates"]}}}},
                            {"name": "macro", "inputSchema": {"properties": {"route": {"enum": ["fred"]}}}},
                            {"name": "news", "inputSchema": {"properties": {"route": {"enum": []}}}},
                            {"name": "community", "inputSchema": {"properties": {"route": {"enum": ["xueqiu"]}}}},
                            {"name": "catalog", "inputSchema": {"properties": {}}},
                        ]
                    },
                },
            )
        t_name = (body.get("params") or {}).get("name")
        if t_name == "catalog":
            payload = {"ok": False, "error_code": "route_migrated"}
        elif url.endswith("/mcp/guidepoint"):
            payload = {
                "ok": True,
                "status": "ok",
                "_sources": [{"document_id": "gp:1", "identity": "expert", "publisher": "Guidepoint"}],
            }
        else:
            payload = {
                "ok": True,
                "status": "ok",
                "_sources": [{"document_id": "doc:1", "identity": "internal_note", "publisher": "Host"}],
            }
        return _make_http_response(
            200,
            {
                "jsonrpc": "2.0",
                "id": body.get("id", 1),
                "result": {"content": [{"type": "text", "text": json.dumps(payload)}]},
            },
        )

    fake_lctl_bin = tmp_path / "fake_launchctl_bin"
    fake_lctl_bin.mkdir(exist_ok=True)
    fake_lctl = fake_lctl_bin / "launchctl"
    fake_lctl.write_text(_FAKE_LAUNCHCTL_BRIDGE_LOADED, encoding="utf-8")
    fake_lctl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_lctl_bin}:{os.environ.get('PATH', '')}")
    urlopen_stub = create_autospec(urllib.request.urlopen, side_effect=_urlopen_side_effect)
    monkeypatch.setattr(urllib.request, "urlopen", urlopen_stub)
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    monkeypatch.setattr(
        sys,
        "argv",
        ["check_bridge.sh", str(bridge_env), str(host_env), str(case_dir), "forward-migrated"],
    )

    exec(compile(py_code, str(CHECK_BRIDGE_SH), "exec"), {"__name__": "__main__"})

    assert "http://127.0.0.1:8951/healthz" in seen_urls
    assert any(u.startswith("http://127.0.0.1:8951/mcp/") for u in seen_urls)


@pytest.mark.enable_socket  # a loopback listener, nothing beyond it
def test_fetch_health_json_bypasses_proxy_env_for_loopback(monkeypatch: pytest.MonkeyPatch) -> None:
    """The admin token must reach the loopback service directly, never an HTTP proxy from the environment."""
    import http.server
    import threading

    seen: list[str | None] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            seen.append(self.headers.get("Authorization"))
            body = json.dumps({"ok": True}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: Any) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
        monkeypatch.delenv("no_proxy", raising=False)
        monkeypatch.delenv("NO_PROXY", raising=False)
        status, payload = ops_status_mod._fetch_health_json(
            f"http://127.0.0.1:{server.server_address[1]}/admin/health",
            bearer_token="tok-123",
        )
    finally:
        server.shutdown()
        server.server_close()
    assert status == 200 and payload == {"ok": True}
    assert seen == ["Bearer tok-123"]


def test_fetch_research_host_health_resolves_admin_token_without_preflight(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Short-observation sampling resolves `DALTON_RESEARCH_ADMIN_TOKEN` and sends `/admin/health`
    without importing the retired `preflight.py` module."""
    assert not hasattr(ops_status_mod, "_import_preflight")
    monkeypatch.delenv("DALTON_RESEARCH_HOST_ENV_FILE", raising=False)
    monkeypatch.delenv("DALTON_RESEARCH_ADMIN_TOKEN", raising=False)

    seen_requests: list[tuple[str, str | None]] = []

    def _open_side_effect(req: urllib.request.Request, timeout: float = 3.0) -> Any:
        del timeout
        seen_requests.append((req.full_url, req.get_header("Authorization")))
        return _make_http_response(200, _full_research_host_health())

    fake_opener = create_autospec(urllib.request.OpenerDirector, instance=True)
    fake_opener.open.side_effect = _open_side_effect
    monkeypatch.setattr(
        urllib.request,
        "build_opener",
        create_autospec(urllib.request.build_opener, return_value=fake_opener),
    )

    # 1. Token from home_dir/.config/dalton/research-host.env
    home_dir = tmp_path / "home"
    (home_dir / ".config" / "dalton").mkdir(parents=True)
    (home_dir / ".config" / "dalton" / "research-host.env").write_text(
        'export DALTON_RESEARCH_ADMIN_TOKEN="tok-from-rh-env"\n',
        encoding="utf-8",
    )
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    (repo_dir / ".env").write_text("DALTON_RESEARCH_ADMIN_TOKEN=tok-from-repo-env\n", encoding="utf-8")

    st1, body1, err1 = ops_status_mod._fetch_research_host_health_json(
        "http://127.0.0.1:8951/healthz",
        repo_root=repo_dir,
        home_dir=home_dir,
    )
    assert st1 == 200 and err1 is None and body1 is not None
    assert seen_requests[-1] == ("http://127.0.0.1:8951/admin/health", "Bearer tok-from-rh-env")

    # 2. Fallback to repo .env when research-host.env is absent
    empty_home = tmp_path / "empty_home"
    empty_home.mkdir()
    st2, body2, err2 = ops_status_mod._fetch_research_host_health_json(
        "http://127.0.0.1:8951",
        repo_root=repo_dir,
        home_dir=empty_home,
    )
    assert st2 == 200 and err2 is None and body2 is not None
    assert seen_requests[-1] == ("http://127.0.0.1:8951/admin/health", "Bearer tok-from-repo-env")

    # 3. Fallback to process env when neither file provides the token
    empty_repo = tmp_path / "empty_repo"
    empty_repo.mkdir()
    monkeypatch.setenv("DALTON_RESEARCH_ADMIN_TOKEN", "tok-from-proc-env")
    st3, body3, err3 = ops_status_mod._fetch_research_host_health_json(
        "http://127.0.0.1:8951/admin/health",
        repo_root=empty_repo,
        home_dir=empty_home,
    )
    assert st3 == 200 and err3 is None and body3 is not None
    assert seen_requests[-1] == ("http://127.0.0.1:8951/admin/health", "Bearer tok-from-proc-env")
