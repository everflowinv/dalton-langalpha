#!/usr/bin/env python3
# auth: oss
"""Standalone Core Batch 6 acceptance checks (`b6_tls_backup_upgrade.py`).

Uses Python standard library + `_lib.py` only (no `httpx`, `psycopg`, or repo `src`
imports) so it runs directly on a bare Linux CI runner alongside `b1` / `b2`.

Verifies on a running Standalone Core (`auth: oss`) stack:
1. `init.sh` loopback / TLS / domain-port / invalid-mode validation, trusted
   proxy defaults (`DALTON_TRUSTED_PROXIES`, `DALTON_TRUSTED_PROXY_HOPS=1`),
   and zero leaked secrets.
2. Caddy configuration & TLS modes:
   - Loopback HTTP mode publishes only port 8088 on `127.0.0.1`.
   - `caddy adapt` succeeds on all four modes (`loopback`, `internal`, `auto`, `custom`).
   - Live `custom` mode startup with an ephemeral self-signed certificate passes
     strict TLS verification (`CERT_REQUIRED` + hostname check), HSTS, and host-port
     HTTP -> HTTPS redirect.
   - Live `internal` CA HTTPS passes strict TLS handshake against Caddy's internal
     root CA, HSTS & security headers, header stripping (`X-Service-Token`, `X-User-Id`),
     404 internal route blocks, host-port HTTP -> HTTPS redirect, access-log redaction
     of `?token` / `Location`, and `127.0.0.1` loopback boundaries.
3. `scripts/standalone/backup.sh` produces a verified zero-downtime backup:
   - Real sentinel chat thread (with persisted messages + replay content) and
     sentinel MinIO upload (`text/plain`) with recorded SHA-256.
   - Plaintext `.env` is never placed in backup folders; `--env-passphrase-file`
     produces AES-256 encrypted `env.enc` with PBKDF2 params recorded in `manifest.json`;
     `--retain` prunes older backups cleanly.
4. `scripts/standalone/restore.sh` (v1: empty target instance only):
   - Decrypts `env.enc` into `.env` (mode 0600) only after target-empty preflight
     passes, unsets all `.env` keys via `env -u` before every `docker compose` call,
     restores objects directly into original bucket name(s), restores DB directly
     into the official database, and restores Caddy CA.
   - Table row counts, sentinel thread row, real SSE `/messages/replay` assistant text,
     sentinel MinIO object SHA-256 & `ContentType`, and Caddy CA fingerprint all match.
   - Re-running `restore.sh` against a non-empty instance is refused with a pointer
     to `STANDALONE-DEPLOY.md` (`down -v`) while the live instance continues serving
     HTTPS 200.
   - Following the manual reset steps (inspect project container volumes ->
     `docker compose down -v`) and re-running `restore.sh` succeeds with identical data.
5. `scripts/standalone/upgrade.sh` performs a same-version rolling upgrade from a
   release tarball: backs up with the old `backup.sh`, tags `pre-upgrade-<ts>` images,
   snapshots `.upgrade-backup/<ts>/`, replaces services, converges with `up -d`, and
   passes HTTPS health & replay content verification.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import importlib
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any

# Allow invoking directly as `python3 tests/standalone/checks/b6_tls_backup_upgrade.py`
_CHECKS_DIR = str(Path(__file__).resolve().parent)
if _CHECKS_DIR not in sys.path:
    sys.path.insert(0, _CHECKS_DIR)
_lib = importlib.import_module("_lib")

LOCAL_DEV_USER = "local-dev-user"
PROBE_EDGE_USER = "probe-edge-user"
FAKE_MODEL_NAME = _lib.FAKE_MODEL_NAME
SENTINEL_WORKSPACE_NAME = "b6-verify-workspace"
SENTINEL_CHAT_PROMPT = "Hello Dalton B6 backup restore sentinel check!"
SENTINEL_UPLOAD_FILENAME = "b6_sentinel_object.txt"
SENTINEL_UPLOAD_PAYLOAD = b"DALTON_B6_MINIO_SENTINEL_DATA\n" * 128
LOG_LEAK_TOKEN_SENTINEL = "b6_redir_secret_token_do_not_log_987654"

KEY_ROW_COUNT_TABLES: tuple[str, ...] = (
    "users",
    "workspaces",
    "conversation_threads",
    "dalton_chat_file_uploads",
    "alembic_version",
    "alembic_version_dalton",
)


def log(msg: str) -> None:
    print(f"[b6_tls_backup_upgrade] {msg}", flush=True)


class _LoopbackTLSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that always dials IPv4 127.0.0.1 while verifying TLS SNI for ``host``."""

    def __init__(
        self,
        server_hostname: str,
        port: int,
        *,
        context: ssl.SSLContext,
        timeout: float = 30.0,
    ) -> None:
        super().__init__(server_hostname, port, timeout=timeout, context=context)
        self._sni_host = server_hostname

    def connect(self) -> None:
        raw_sock = socket.create_connection(("127.0.0.1", self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=self._sni_host)


def _https_request(
    method: str,
    server_hostname: str,
    port: int,
    path: str,
    *,
    context: ssl.SSLContext,
    headers: dict[str, str] | None = None,
    json_body: Any = None,
    data: bytes | None = None,
    timeout: float = 30.0,
) -> _lib.HttpResponse:
    req_headers: dict[str, str] = {"Host": f"{server_hostname}:{port}"}
    if headers:
        req_headers.update(headers)
    payload: bytes | None = data
    if json_body is not None:
        payload = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        if not any(k.lower() == "content-type" for k in req_headers):
            req_headers["Content-Type"] = "application/json"

    conn = _LoopbackTLSConnection(server_hostname, port, context=context, timeout=timeout)
    try:
        conn.request(method.upper(), path, body=payload, headers=req_headers)
        resp = conn.getresponse()
        body = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return _lib.HttpResponse(status=resp.status, headers=resp_headers, body=body)
    finally:
        conn.close()


def _parse_sse_bytes(raw: bytes) -> list[_lib.SSEEvent]:
    events: list[_lib.SSEEvent] = []
    buf: list[str] = []
    for raw_line in raw.splitlines():
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if line == "":
            if buf:
                ev = _lib.parse_sse_block(buf)
                buf = []
                if ev is not None:
                    events.append(ev)
        else:
            buf.append(line)
    if buf:
        ev = _lib.parse_sse_block(buf)
        if ev is not None:
            events.append(ev)
    return events


def _http_raw_request(
    method: str,
    port: int,
    path: str,
    *,
    host_header: str = "localhost",
    timeout: float = 15.0,
) -> _lib.HttpResponse:
    """Single-hop plain HTTP request to 127.0.0.1:<port> without following redirects."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request(method.upper(), path, headers={"Host": host_header})
        resp = conn.getresponse()
        body = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return _lib.HttpResponse(status=resp.status, headers=resp_headers, body=body)
    finally:
        conn.close()


def _wait_for_caddy_internal_ca(
    compose_cmd: list[str],
    cwd: Path,
    *,
    env: dict[str, str] | None = None,
    timeout: float = 60.0,
) -> bytes:
    deadline = time.monotonic() + timeout
    last_err = ""
    while time.monotonic() < deadline:
        proc = subprocess.run(
            [*compose_cmd, "exec", "-T", "edge", "cat", "/data/caddy/pki/authorities/local/root.crt"],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            check=False,
            timeout=15,
        )
        if proc.returncode == 0 and b"BEGIN CERTIFICATE" in proc.stdout:
            return proc.stdout
        last_err = (proc.stderr or b"").decode("utf-8", errors="replace")[-300:]
        time.sleep(1.5)
    raise TimeoutError(f"Caddy internal CA root.crt not ready within {timeout}s (last: {last_err})")


def _wait_for_https_ready(
    server_hostname: str,
    port: int,
    path: str,
    *,
    context: ssl.SSLContext,
    timeout: float = 90.0,
) -> _lib.HttpResponse:
    deadline = time.monotonic() + timeout
    last_err = "no response"
    while time.monotonic() < deadline:
        try:
            resp = _https_request("GET", server_hostname, port, path, context=context, timeout=10.0)
            if resp.status == 200:
                return resp
            last_err = f"HTTP {resp.status}: {resp.text[:200]}"
        except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
            last_err = f"{type(exc).__name__}: {exc}"
        time.sleep(1.5)
    raise TimeoutError(
        f"HTTPS endpoint https://{server_hostname}:{port}{path} not ready within {timeout}s "
        f"(last: {last_err})"
    )


def _container_id(ctx: _lib.ComposeContext, service: str) -> str:
    ids = [
        line.strip()
        for line in ctx.compose("ps", "-q", service).stdout.decode("utf-8").splitlines()
        if line.strip()
    ]
    assert ids, f"No running container ID found for service {service!r}"
    return ids[0]


def _inspect_published_host_ips(container_id: str) -> list[tuple[str, str, str]]:
    """Return ``[(container_port, host_ip, host_port), ...]`` for all published bindings."""
    raw = subprocess.check_output(["docker", "inspect", container_id], text=True, timeout=30)
    data = json.loads(raw)
    assert data, f"docker inspect returned empty data for {container_id}"
    ports_map = (data[0].get("NetworkSettings") or {}).get("Ports") or {}
    bindings: list[tuple[str, str, str]] = []
    for cport, entries in ports_map.items():
        if not entries:
            continue
        for entry in entries:
            bindings.append((cport, str(entry.get("HostIp", "")), str(entry.get("HostPort", ""))))
    return bindings


def _run_cmd(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    check: bool = True,
    redact_env: dict[str, str] | None = None,
    timeout: float = 300.0,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        out = proc.stdout or ""
        err = proc.stderr or ""
        if redact_env:
            out = _lib._redact_secrets_text(out, redact_env)
            err = _lib._redact_secrets_text(err, redact_env)
        raise RuntimeError(
            f"Command failed (rc={proc.returncode}): {cmd[0]} {cmd[1] if len(cmd) > 1 else ''}\n"
            f"STDOUT:\n{out[-2000:]}\nSTDERR:\n{err[-2000:]}"
        )
    return proc


def _tls_compose_files(ctx: _lib.ComposeContext) -> list[Path]:
    tls_file = (ctx.work_dir / "deploy" / "standalone" / "docker-compose.tls.yml").resolve()
    assert tls_file.is_file(), f"Missing {tls_file}"
    files = list(ctx.compose_files)
    if tls_file not in files:
        files.append(tls_file)
    return files


def _tls_ctx(ctx: _lib.ComposeContext) -> _lib.ComposeContext:
    return _lib.ComposeContext(
        work_dir=ctx.work_dir,
        compose_files=_tls_compose_files(ctx),
        artifacts_dir=ctx.artifacts_dir,
        edge_url=ctx.edge_url,
        project_name=ctx.project_name,
    )


_INIT_STAGE_SCRIPTS: tuple[str, ...] = (
    "init.sh",
    "env_tokens.sh",
    "_compose_env.sh",
)


def _stage_init_dir(src_work_dir: Path, dst_dir: Path) -> Path:
    script_dir = dst_dir / "scripts" / "standalone"
    script_dir.mkdir(parents=True, exist_ok=True)
    for rel_script in _INIT_STAGE_SCRIPTS:
        shutil.copy2(src_work_dir / "scripts" / "standalone" / rel_script, script_dir / rel_script)
    shutil.copy2(src_work_dir / ".env.core.example", dst_dir / ".env.core.example")
    return script_dir / "init.sh"


def check_init_tls_modes(ctx: _lib.ComposeContext) -> None:
    log("1/6 Checking init.sh loopback/TLS modes, domain-port guard, trusted proxies & secret silence...")
    cases = (
        (
            "loopback-default",
            ["--domain", "localhost"],
            {
                "DOMAIN": "localhost",
                "DALTON_AUTH_MODE": "local",
                "VITE_DALTON_AUTH": "local",
                "DALTON_TLS_MODE": "loopback",
                "DALTON_EDGE_TLS_BIND": "127.0.0.1",
                "DALTON_CORE_INTERNAL_SUBNET": "172.31.250.0/24",
                "DALTON_TRUSTED_PROXY_HOPS": "1",
                "COMPOSE_FILE": "docker-compose.yml:docker-compose.core.yml",
                "PUBLIC_APP_URL": "http://127.0.0.1:8088",
            },
        ),
        (
            "loopback-internal",
            ["--domain", "localhost", "--tls-mode", "internal"],
            {
                "DOMAIN": "localhost",
                "DALTON_AUTH_MODE": "local",
                "VITE_DALTON_AUTH": "local",
                "DALTON_TLS_MODE": "internal",
                "DALTON_EDGE_TLS_BIND": "127.0.0.1",
                "DALTON_EDGE_HTTP_PORT": "18080",
                "DALTON_EDGE_HTTPS_PORT": "18443",
                "COMPOSE_FILE": "docker-compose.yml:docker-compose.core.yml:deploy/standalone/docker-compose.tls.yml",
                "PUBLIC_APP_URL": "https://localhost:18443",
            },
        ),
        (
            "loopback-ipv6-internal",
            ["--domain", "::1", "--tls-mode", "internal"],
            {
                "DOMAIN": "::1",
                "DALTON_AUTH_MODE": "local",
                "VITE_DALTON_AUTH": "local",
                "DALTON_TLS_MODE": "internal",
                "DALTON_EDGE_TLS_BIND": "[::1]",
                "DALTON_CADDY_HOST": "[::1]",
                "DALTON_EDGE_HTTP_PORT": "18080",
                "DALTON_EDGE_HTTPS_PORT": "18443",
                "COMPOSE_FILE": "docker-compose.yml:docker-compose.core.yml:deploy/standalone/docker-compose.tls.ipv6.yml",
                "PUBLIC_APP_URL": "https://[::1]:18443",
            },
        ),
        (
            "loopback-auto-stays-loopback",
            ["--domain", "localhost", "--tls-mode", "auto"],
            {
                "DOMAIN": "localhost",
                "DALTON_AUTH_MODE": "local",
                "VITE_DALTON_AUTH": "local",
                "DALTON_TLS_MODE": "auto",
                "DALTON_EDGE_TLS_BIND": "127.0.0.1",
                "DALTON_EDGE_HTTP_PORT": "18080",
                "DALTON_EDGE_HTTPS_PORT": "18443",
                "PUBLIC_APP_URL": "https://localhost:18443",
            },
        ),
    )

    with tempfile.TemporaryDirectory(prefix="b6-init-check-") as tmpdir:
        tmp_root = Path(tmpdir)
        for name, extra_args, expected in cases:
            case_dir = tmp_root / name
            init_copy = _stage_init_dir(ctx.work_dir, case_dir)
            proc = _run_cmd(
                [
                    "bash",
                    str(init_copy),
                    "--non-interactive",
                    "--skip-sandbox-build",
                    *extra_args,
                ],
                cwd=case_dir,
                timeout=60,
            )
            env_path = case_dir / ".env"
            parsed = _lib.load_env_file(env_path)
            assert "DALTON_TRUSTED_PROXIES" not in parsed, (
                "init.sh must not hardcode DALTON_TRUSTED_PROXIES (derived from DALTON_CORE_INTERNAL_SUBNET in compose)"
            )
            assert not parsed.get("DALTON_ALLOW_DEV_OSS_AUTH"), (
                f"init.sh {extra_args}: fresh install defaults to local auth and must not set DALTON_ALLOW_DEV_OSS_AUTH"
            )
            for key, want in expected.items():
                got = parsed.get(key)
                assert got == want, (
                    f"init.sh {extra_args}: expected {key}={want!r}, got {got!r}"
                )
            combined_out = (proc.stdout or "") + "\n" + (proc.stderr or "")
            for secret_key in _lib.SECRET_ENV_KEYS:
                secret_val = (parsed.get(secret_key) or "").strip()
                if len(secret_val) >= 12:
                    assert secret_val not in combined_out, (
                        f"init.sh leaked {secret_key} to stdout/stderr!"
                    )

        # Pre-existing non-loopback listen address must be rewritten to 127.0.0.1 even with no flags
        stale_dir = tmp_root / "rewrite-stale-bind"
        init_stale = _stage_init_dir(ctx.work_dir, stale_dir)
        stale_env = stale_dir / ".env"
        stale_env.write_text(
            "DOMAIN=localhost\nDALTON_TLS_MODE=auto\nDALTON_EDGE_TLS_BIND=0.0.0.0\n",
            encoding="utf-8",
        )
        os.chmod(stale_env, 0o600)
        _run_cmd(
            ["bash", str(init_stale), "--non-interactive", "--skip-sandbox-build"],
            cwd=stale_dir,
            timeout=60,
        )
        assert _lib.load_env_file(stale_env).get("DALTON_EDGE_TLS_BIND") == "127.0.0.1", (
            "init.sh must rewrite a pre-existing DALTON_EDGE_TLS_BIND to 127.0.0.1 for a loopback domain"
        )

        # A public domain turns on local sign-in, automatic HTTPS, and 0.0.0.0:80/443 binding.
        pub_dir = tmp_root / "public-domain"
        init_pub = _stage_init_dir(ctx.work_dir, pub_dir)
        res_pub = _run_cmd(
            ["bash", str(init_pub), "--non-interactive", "--skip-sandbox-build", "--domain", "dalton.example.com"],
            cwd=pub_dir,
            check=False,
            timeout=60,
        )
        pub_env_path = pub_dir / ".env"
        pub_env = _lib.load_env_file(pub_env_path) if pub_env_path.exists() else {}
        assert res_pub.returncode == 0, (
            f"Expected init.sh to accept a public domain: rc={res_pub.returncode}\n{res_pub.stderr[-800:]}"
        )
        for key, want in (
            ("DOMAIN", "dalton.example.com"),
            ("DALTON_AUTH_MODE", "local"),
            ("VITE_DALTON_AUTH", "local"),
            ("DALTON_TLS_MODE", "auto"),
            ("DALTON_EDGE_TLS_BIND", "0.0.0.0"),
            ("DALTON_EDGE_HTTP_PORT", "80"),
            ("DALTON_EDGE_HTTPS_PORT", "443"),
        ):
            assert pub_env.get(key) == want, f"Expected {key}={want} for a public domain, got {pub_env.get(key)!r}"
        assert not pub_env.get("DALTON_ALLOW_DEV_OSS_AUTH"), (
            "A public domain must not keep DALTON_ALLOW_DEV_OSS_AUTH"
        )

        # Verify compose config (without starting the stack) publishes edge on 0.0.0.0:80 and 0.0.0.0:443.
        clean_compose_env = os.environ.copy()
        for var in (
            "COMPOSE_FILE",
            "COMPOSE_PROJECT_NAME",
            "COMPOSE_PROFILES",
            "DOMAIN",
            "DALTON_TLS_MODE",
            "DALTON_AUTH_MODE",
            "DALTON_ALLOW_DEV_OSS_AUTH",
            "DALTON_EDGE_TLS_BIND",
            "DALTON_EDGE_HTTP_PORT",
            "DALTON_EDGE_HTTPS_PORT",
        ):
            clean_compose_env.pop(var, None)
        pub_cfg_proc = _run_cmd(
            [
                "docker",
                "compose",
                "--project-directory",
                str(ctx.work_dir),
                "-f",
                str(ctx.work_dir / "docker-compose.yml"),
                "-f",
                str(ctx.work_dir / "docker-compose.core.yml"),
                "-f",
                str(ctx.work_dir / "deploy" / "standalone" / "docker-compose.tls.yml"),
                "--env-file",
                str(pub_env_path),
                "config",
                "--format",
                "json",
            ],
            cwd=ctx.work_dir,
            env=clean_compose_env,
            redact_env=pub_env,
            timeout=30,
        )
        pub_cfg = json.loads(pub_cfg_proc.stdout)
        edge_ports = ((pub_cfg.get("services") or {}).get("edge") or {}).get("ports") or []
        published_by_target = {
            int(p["target"]): (str(p.get("host_ip") or ""), str(p.get("published") or ""))
            for p in edge_ports
            if isinstance(p, dict) and p.get("target") is not None
        }
        assert published_by_target == {
            80: ("0.0.0.0", "80"),
            443: ("0.0.0.0", "443"),
        }, f"Expected public-domain TLS compose config to publish edge on 0.0.0.0:80/443, got {edge_ports!r}"

        # Domain with port must be rejected
        port_dir = tmp_root / "reject-port"
        init_port = _stage_init_dir(ctx.work_dir, port_dir)
        res_port = _run_cmd(
            ["bash", str(init_port), "--non-interactive", "--skip-sandbox-build", "--domain", "https://localhost:8443/"],
            cwd=port_dir,
            check=False,
            timeout=30,
        )
        assert res_port.returncode == 2, f"Expected exit 2 for host:port, got {res_port.returncode}"

    log("1/6 OK (init.sh modes, loopback guards, trusted proxy defaults & secret silence verified).")


def check_loopback_ports_caddy_adapt_and_custom_tls(ctx: _lib.ComposeContext) -> None:
    log("2/6 Verifying loopback 8088-only port publish, `caddy adapt` on all 4 modes, and live `custom` TLS...")

    # 2a. Loopback HTTP mode must publish ONLY port 8088 on 127.0.0.1
    loopback_bindings = _inspect_published_host_ips(_container_id(ctx, "edge"))
    assert len(loopback_bindings) == 1, (
        f"Loopback HTTP mode should publish only port 8088, got {loopback_bindings}"
    )
    cport, host_ip, _host_port = loopback_bindings[0]
    assert cport == "8088/tcp" and host_ip == "127.0.0.1", (
        f"Expected single 127.0.0.1 -> 8088/tcp binding in loopback mode, got {loopback_bindings}"
    )

    # 2b. Run `caddy adapt` for all four modes (including loopback auto & IPv6 internal)
    adapt_cases = (
        ("loopback", "localhost", "18443"),
        ("internal", "localhost", "18443"),
        ("internal", "[::1]", "18443"),
        ("auto", "dalton.example.com", "443"),
        ("auto", "localhost", "18443"),
        ("custom", "localhost", "18443"),
    )
    for mode, domain, https_port in adapt_cases:
        proc = _run_cmd(
            ctx.compose_cmd(
                "exec",
                "-T",
                "-e",
                f"DALTON_TLS_MODE={mode}",
                "-e",
                f"DOMAIN={domain}",
                "-e",
                f"DALTON_EDGE_HTTPS_PORT={https_port}",
                "edge",
                "caddy",
                "adapt",
                "--config",
                "/etc/caddy/Caddyfile",
                "--adapter",
                "caddyfile",
            ),
            cwd=ctx.work_dir,
            timeout=30,
            redact_env=ctx.env,
        )
        adapted = json.loads(proc.stdout)
        assert "apps" in adapted and "http" in adapted["apps"], (
            f"caddy adapt output for mode={mode} missing apps.http"
        )
        default_enc = (
            ((adapted.get("logging") or {}).get("logs") or {})
            .get("default", {})
            .get("encoder")
            or {}
        )
        assert default_enc.get("format") == "filter", (
            f"caddy adapt output for mode={mode} missing filter encoder on default/error log"
        )
        default_fields = default_enc.get("fields") or {}
        for req_field in (
            "request>headers>X-Langalpha-Owner",
            "request>headers>X-LangAlpha-Owner",
            "request>headers>Authorization",
            "request>headers>Cookie",
        ):
            assert (default_fields.get(req_field) or {}).get("filter") == "delete", (
                f"caddy adapt default/error log for mode={mode} missing delete filter on {req_field}"
            )
        if mode == "auto" and https_port == "18443":
            assert ":18443" in proc.stdout, (
                "Loopback auto mode HTTP->HTTPS redirect must include host port :18443"
            )
        if domain == "[::1]" and https_port == "18443":
            assert (
                "[{http.regexp.ipv6_host.1}]:18443" in proc.stdout
                or "[{re.ipv6_host.1}]:18443" in proc.stdout
            ), f"IPv6 HTTP->HTTPS redirect must preserve brackets around IPv6 host: {proc.stdout[-800:]}"
    log("2b OK (`caddy adapt` passed for loopback, internal, IPv6 internal, auto, loopback auto :18443, and custom).")

    # 2c. Start `custom` mode once with an ephemeral self-signed certificate and complete strict handshake
    env_file = ctx.work_dir / ".env"
    saved_env_bytes = env_file.read_bytes()
    tls_context = _tls_ctx(ctx)

    with tempfile.TemporaryDirectory(prefix="b6-custom-certs-") as cert_tmp:
        cert_dir = Path(cert_tmp)
        cert_pem = cert_dir / "cert.pem"
        key_pem = cert_dir / "key.pem"
        _run_cmd(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-sha256",
                "-days",
                "1",
                "-nodes",
                "-keyout",
                str(key_pem),
                "-out",
                str(cert_pem),
                "-subj",
                "/CN=localhost",
                "-addext",
                "subjectAltName=DNS:localhost,IP:127.0.0.1",
            ],
            cwd=cert_dir,
            timeout=30,
        )
        os.chmod(key_pem, 0o600)
        os.chmod(cert_pem, 0o644)

        try:
            _run_cmd(
                [
                    "bash",
                    str(ctx.work_dir / "scripts" / "standalone" / "init.sh"),
                    "--non-interactive",
                    "--skip-sandbox-build",
                    "--domain",
                    "localhost",
                    "--tls-mode",
                    "custom",
                    "--tls-cert-dir",
                    str(cert_dir),
                ],
                cwd=ctx.work_dir,
                redact_env=ctx.env,
                timeout=60,
            )
            custom_env = _lib.load_env_file(env_file)
            http_port = int(custom_env.get("DALTON_EDGE_HTTP_PORT") or "18080")
            https_port = int(custom_env.get("DALTON_EDGE_HTTPS_PORT") or "18443")

            tls_context.compose("up", "-d", "--no-deps", "--force-recreate", "edge")
            ssl_ctx = ssl.create_default_context(cafile=str(cert_pem))
            ssl_ctx.check_hostname = True
            ssl_ctx.verify_mode = ssl.CERT_REQUIRED

            _wait_for_https_ready("localhost", https_port, "/__probe/health", context=ssl_ctx, timeout=90.0)
            resp = _https_request("GET", "localhost", https_port, "/", context=ssl_ctx)
            assert resp.status == 200, f"Custom TLS GET / failed: {resp.status}"
            assert "max-age=" in resp.headers.get("strict-transport-security", ""), (
                f"Custom TLS missing HSTS header: {resp.headers}"
            )

            redir = _http_raw_request("GET", http_port, "/custom-check", host_header="localhost")
            assert redir.status in (301, 302, 308), f"Custom TLS HTTP redirect failed: {redir.status}"
            assert redir.headers.get("location") == f"https://localhost:{https_port}/custom-check", (
                f"Custom TLS redirect location mismatch: {redir.headers.get('location')!r}"
            )
            log(f"2c OK (live custom TLS handshake, HSTS, and redirect to :{https_port} verified).")
        finally:
            env_file.write_bytes(saved_env_bytes)
            os.chmod(env_file, 0o600)
            ctx.compose("up", "-d", "--no-deps", "--force-recreate", "edge")
            _lib.wait_for_http_ready(f"{ctx.edge_url}/__probe/health", timeout=60.0)

    # 2d. Edge startup guard: init.sh --domain localhost defaults .env to DALTON_AUTH_MODE=local
    #     (with DALTON_ALLOW_DEV_OSS_AUTH unset). To test the oss non-loopback bind refusal,
    #     explicitly rewrite .env to DALTON_AUTH_MODE=oss (+ DALTON_ALLOW_DEV_OSS_AUTH=1 and
    #     LANGALPHA_OWNER_SECRET) inside try/finally and export DALTON_EDGE_TLS_BIND=0.0.0.0;
    #     recreating ONLY `edge` with the TLS overlay must exit non-zero and log the refusal
    #     reason without starting Caddy.
    cur_env_map = _lib.load_env_file(env_file)
    assert cur_env_map.get("DALTON_AUTH_MODE") == "local", (
        f"Expected .env DALTON_AUTH_MODE=local from init.sh --domain localhost default, "
        f"got {cur_env_map.get('DALTON_AUTH_MODE')!r}"
    )
    assert not cur_env_map.get("DALTON_ALLOW_DEV_OSS_AUTH"), (
        f"Expected .env to omit DALTON_ALLOW_DEV_OSS_AUTH under init.sh default, "
        f"got {cur_env_map.get('DALTON_ALLOW_DEV_OSS_AUTH')!r}"
    )
    guard_owner_secret = (
        _lib.oss_owner_headers(ctx).get(_lib.OWNER_HEADER_NAME)
        or secrets.token_hex(32)
    )
    _lib.record_runtime_secret("B6_GUARD_OWNER_SECRET", guard_owner_secret)
    guard_redact_env = {**ctx.env, _lib.OWNER_SECRET_ENV_KEY: guard_owner_secret}
    guard_shell_env = os.environ.copy()
    guard_shell_env["DALTON_EDGE_TLS_BIND"] = "0.0.0.0"
    guard_shell_env.pop("DALTON_AUTH_MODE", None)
    guard_shell_env.pop("DALTON_PROFILE", None)
    guard_shell_env.pop("APP_ENV", None)
    guard_shell_env.pop(_lib.OWNER_SECRET_ENV_KEY, None)
    try:
        oss_guard_env_text = _rewrite_env_keys(
            saved_env_bytes.decode("utf-8"),
            {
                "DALTON_AUTH_MODE": "oss",
                "DALTON_ALLOW_DEV_OSS_AUTH": "1",
                "HOST_MODE": "oss",
                _lib.OWNER_SECRET_ENV_KEY: guard_owner_secret,
            },
        )
        env_file.write_text(oss_guard_env_text, encoding="utf-8")
        os.chmod(env_file, 0o600)
        _run_cmd(
            tls_context.compose_cmd("up", "-d", "--no-deps", "--force-recreate", "edge"),
            cwd=ctx.work_dir,
            env=guard_shell_env,
            redact_env=guard_redact_env,
            timeout=60,
        )
        edge_cid_proc = _run_cmd(
            tls_context.compose_cmd("ps", "-a", "-q", "edge"),
            cwd=ctx.work_dir,
            env=guard_shell_env,
            redact_env=guard_redact_env,
            timeout=30,
        )
        edge_cids = [ln.strip() for ln in edge_cid_proc.stdout.splitlines() if ln.strip()]
        assert edge_cids, "Expected edge container ID after up -d --no-deps edge"
        bad_edge_cid = edge_cids[0]

        deadline = time.monotonic() + 20.0
        exit_code = 0
        status = ""
        logs_text = ""
        while time.monotonic() < deadline:
            insp = _run_cmd(
                ["docker", "inspect", "--format", "{{json .State}}", bad_edge_cid],
                cwd=ctx.work_dir,
                timeout=15,
            )
            state = json.loads(insp.stdout.strip())
            exit_code = int(state.get("ExitCode") or 0)
            status = str(state.get("Status") or "")
            logs_proc = _run_cmd(
                ["docker", "logs", bad_edge_cid],
                cwd=ctx.work_dir,
                check=False,
                redact_env=guard_redact_env,
                timeout=15,
            )
            logs_text = (logs_proc.stdout or "") + "\n" + (logs_proc.stderr or "")
            if (
                exit_code != 0
                and status in ("exited", "restarting")
                and "DALTON_EDGE_TLS_BIND" in logs_text
            ):
                break
            time.sleep(0.25)

        assert exit_code != 0 and status in ("exited", "restarting"), (
            f"Expected edge container to exit non-zero on non-loopback bind with oss auth; "
            f"status={status!r}, exit_code={exit_code}, logs={logs_text[-800:]}"
        )
        assert "DALTON_EDGE_TLS_BIND" in logs_text and "DALTON_AUTH_MODE=local" in logs_text, (
            f"Expected edge refusal reason in logs, got:\n{logs_text[-800:]}"
        )
        assert "serving initial configuration" not in logs_text, (
            f"Caddy must not start when edge bind guard fails:\n{logs_text[-800:]}"
        )
        log(
            f"2d OK (edge refused non-loopback DALTON_EDGE_TLS_BIND=0.0.0.0 with oss auth: "
            f"status={status}, exit={exit_code})."
        )
    finally:
        env_file.write_bytes(saved_env_bytes)
        os.chmod(env_file, 0o600)
        ctx.compose("up", "-d", "--no-deps", "--force-recreate", "edge")
        _lib.wait_for_http_ready(f"{ctx.edge_url}/__probe/health", timeout=60.0)


def seed_sentinel_data(ctx: _lib.ComposeContext) -> dict[str, str]:
    log("Seeding deterministic B6 workspace, real chat thread (with messages), and MinIO upload sentinel...")
    ctx.psql_exec(
        f"""
        INSERT INTO users (user_id, email, name)
        VALUES
            ('{LOCAL_DEV_USER}', 'local-dev@localhost.test', 'Local Dev User'),
            ('{PROBE_EDGE_USER}', 'probe-edge@localhost.test', 'Probe Edge User')
        ON CONFLICT (user_id) DO NOTHING;
        """
    )
    # Configure the CI fake Responses API provider/model via HTTP API (self-contained & idempotent).
    owner_headers = _lib.oss_owner_headers(ctx)
    _lib.configure_fake_llm_model(ctx, model_name=FAKE_MODEL_NAME, headers=owner_headers)

    ws_resp = _lib.http_request(
        "POST",
        f"{ctx.edge_url}/api/v1/workspaces",
        headers=owner_headers,
        json_body={"name": SENTINEL_WORKSPACE_NAME},
    )
    assert ws_resp.status == 201, f"Create sentinel workspace failed: {ws_resp.status} {ws_resp.text}"
    workspace_id = ws_resp.json()["workspace_id"]

    # Send a real chat turn via fake-llm so checkpoints & messages are persisted for replay verification
    chat_events: list[_lib.SSEEvent] = []
    with _lib.open_sse_stream(
        "POST",
        f"{ctx.edge_url}/api/v1/threads/messages",
        headers=owner_headers,
        json_body={
            "workspace_id": workspace_id,
            "llm_model": FAKE_MODEL_NAME,
            "messages": [{"role": "user", "content": SENTINEL_CHAT_PROMPT}],
        },
        timeout=180.0,
    ) as (status, _headers, stream):
        assert status == 200, f"Sentinel chat POST failed: HTTP {status}"
        for ev in stream:
            chat_events.append(ev)
            if ev.event == "error":
                raise AssertionError(f"Sentinel chat stream emitted error: {ev.raw_data}")

    thread_id = _lib.extract_thread_id(chat_events)
    assert thread_id, f"No thread_id in sentinel chat events: {[e.event for e in chat_events]}"
    chat_text = _lib.extract_assistant_text(chat_events).strip()
    assert chat_text, "Sentinel chat stream returned empty assistant text"

    # Capture baseline /messages/replay SSE body before backup
    replay_events: list[_lib.SSEEvent] = []
    with _lib.open_sse_stream(
        "GET",
        f"{ctx.edge_url}/api/v1/threads/{thread_id}/messages/replay",
        headers=owner_headers,
        timeout=60.0,
    ) as (rstatus, _rheaders, rstream):
        assert rstatus == 200, f"Baseline replay GET failed: HTTP {rstatus}"
        for ev in rstream:
            replay_events.append(ev)
    assert "replay_done" in [e.event for e in replay_events], "Baseline replay missing replay_done"
    baseline_replay_text = _lib.extract_assistant_text(replay_events).strip()
    assert baseline_replay_text, "Baseline replay assistant text is empty"

    payload_sha = hashlib.sha256(SENTINEL_UPLOAD_PAYLOAD).hexdigest()
    init_resp = _lib.http_request(
        "POST",
        f"{ctx.edge_url}/api/v1/dalton/chat-uploads",
        headers=owner_headers,
        json_body={
            "workspace_id": workspace_id,
            "filename": SENTINEL_UPLOAD_FILENAME,
            "size_bytes": len(SENTINEL_UPLOAD_PAYLOAD),
            "mime_type": "text/plain",
            "sha256": payload_sha,
        },
    )
    assert init_resp.status == 200, f"Initiate sentinel upload failed: {init_resp.status} {init_resp.text}"
    upload_id = init_resp.json()["upload_id"]

    part_resp = _lib.http_request(
        "PUT",
        f"{ctx.edge_url}/api/v1/dalton/chat-uploads/{upload_id}/parts/1",
        headers=_lib.oss_owner_headers(
            ctx,
            extra={
                "Content-Type": "text/plain",
                "X-Part-Sha256": payload_sha,
            },
        ),
        data=SENTINEL_UPLOAD_PAYLOAD,
    )
    assert part_resp.status == 200, f"Upload sentinel part failed: {part_resp.status} {part_resp.text}"

    comp_resp = _lib.http_request(
        "POST",
        f"{ctx.edge_url}/api/v1/dalton/chat-uploads/{upload_id}/complete",
        headers=owner_headers,
        json_body={"sha256": payload_sha},
    )
    assert comp_resp.status == 200, f"Complete sentinel upload failed: {comp_resp.status} {comp_resp.text}"

    object_key = ctx.psql_query(
        f"SELECT object_key FROM dalton_chat_file_uploads WHERE upload_id = '{upload_id}';"
    )
    assert object_key, f"Could not resolve object_key for upload {upload_id}"
    bucket_name = ctx.env.get("DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME") or "chat-uploads"

    # Also initiate an in-progress multipart upload (state='uploading', no final MinIO object)
    # to verify both backup.sh and restore.sh skip 'uploading' records and report the skipped count.
    uploading_init = _lib.http_request(
        "POST",
        f"{ctx.edge_url}/api/v1/dalton/chat-uploads",
        headers=owner_headers,
        json_body={
            "workspace_id": workspace_id,
            "filename": "b6-in-progress-upload.txt",
            "size_bytes": 64,
            "mime_type": "text/plain",
        },
    )
    assert uploading_init.status == 200, (
        f"Initiate in-progress sentinel upload failed: {uploading_init.status} {uploading_init.text}"
    )
    uploading_id = uploading_init.json()["upload_id"]
    uploading_state = ctx.psql_query(
        f"SELECT state FROM dalton_chat_file_uploads WHERE upload_id = '{uploading_id}';"
    )
    assert uploading_state == "uploading", (
        f"Expected in-progress upload {uploading_id} to have state='uploading', got {uploading_state!r}"
    )

    log(
        f"Seeded sentinel workspace={workspace_id}, thread={thread_id} "
        f"(replay_len={len(baseline_replay_text)}), upload={upload_id} (ready), "
        f"uploading={uploading_id} (uploading), key={bucket_name}/{object_key}."
    )
    return {
        "workspace_id": workspace_id,
        "thread_id": thread_id,
        "upload_id": upload_id,
        "uploading_id": uploading_id,
        "bucket": bucket_name,
        "object_key": object_key,
        "payload_sha": payload_sha,
        "replay_text": baseline_replay_text,
    }


def check_internal_ca_https_and_boundaries(
    ctx: _lib.ComposeContext,
) -> tuple[bytes, int, int]:
    log("3/6 Switching edge to Caddy internal CA HTTPS and verifying TLS, HSTS, redirect port & log redaction...")
    init_script = ctx.work_dir / "scripts" / "standalone" / "init.sh"
    _run_cmd(
        [
            "bash",
            str(init_script),
            "--non-interactive",
            "--skip-sandbox-build",
            "--domain",
            "localhost",
            "--tls-mode",
            "internal",
        ],
        cwd=ctx.work_dir,
        redact_env=ctx.env,
        timeout=60,
    )
    refreshed_env = _lib.load_env_file(ctx.work_dir / ".env")
    http_port = int(refreshed_env.get("DALTON_EDGE_HTTP_PORT") or "18080")
    https_port = int(refreshed_env.get("DALTON_EDGE_HTTPS_PORT") or "18443")

    tls_context = _tls_ctx(ctx)
    tls_context.compose("up", "-d", "--no-deps", "--force-recreate", "edge")
    ca_pem = _wait_for_caddy_internal_ca(tls_context.compose_cmd(), ctx.work_dir, timeout=60.0)

    with tempfile.NamedTemporaryFile(prefix="b6-caddy-ca-", suffix=".crt", delete=False) as fp:
        fp.write(ca_pem)
        ca_path = Path(fp.name)
    try:
        ssl_ctx = ssl.create_default_context(cafile=str(ca_path))
        ssl_ctx.check_hostname = True
        ssl_ctx.verify_mode = ssl.CERT_REQUIRED

        # 3a. HTTPS liveness, HSTS & security headers
        _wait_for_https_ready("localhost", https_port, "/__probe/health", context=ssl_ctx, timeout=90.0)
        root_resp = _https_request("GET", "localhost", https_port, "/", context=ssl_ctx)
        assert root_resp.status == 200, f"HTTPS GET / failed: {root_resp.status}"
        assert root_resp.headers.get("x-content-type-options") == "nosniff", (
            f"Missing nosniff header over HTTPS: {root_resp.headers}"
        )
        assert root_resp.headers.get("x-frame-options") == "SAMEORIGIN", (
            f"Missing X-Frame-Options header over HTTPS: {root_resp.headers}"
        )
        assert "max-age=" in root_resp.headers.get("strict-transport-security", ""), (
            f"Missing HSTS header on internal mode: {root_resp.headers}"
        )
        assert "server" not in root_resp.headers, (
            f"Server header leaked over HTTPS: {root_resp.headers}"
        )

        # 3b. Internal header stripping over HTTPS (/__probe/headers and /api/v1/users/me)
        token = ctx.internal_service_token
        probe_resp = _https_request(
            "GET",
            "localhost",
            https_port,
            "/__probe/headers",
            context=ssl_ctx,
            headers={
                "X-Service-Token": token,
                "X-User-Id": PROBE_EDGE_USER,
                "X-Probe-Sentinel": "b6-https-keep",
            },
        )
        assert probe_resp.status == 200, f"HTTPS /__probe/headers failed: {probe_resp.status}"
        echo_headers = {k.lower(): v for k, v in (probe_resp.json().get("headers") or {}).items()}
        assert echo_headers.get("x-probe-sentinel") == "b6-https-keep", (
            f"Sentinel missing over HTTPS: {echo_headers}"
        )
        assert "x-service-token" not in echo_headers, "HTTPS edge leaked X-Service-Token!"
        assert "x-user-id" not in echo_headers, "HTTPS edge leaked X-User-Id!"

        me_resp = _https_request(
            "GET",
            "localhost",
            https_port,
            "/api/v1/users/me",
            context=ssl_ctx,
            headers=_lib.oss_owner_headers(
                ctx,
                extra={
                    "X-Service-Token": token,
                    "X-User-Id": PROBE_EDGE_USER,
                },
            ),
        )
        assert me_resp.status == 200, f"HTTPS /api/v1/users/me failed: {me_resp.status} {me_resp.text}"
        assert me_resp.json()["user"]["user_id"] == LOCAL_DEV_USER, (
            f"HTTPS edge honored forged headers: {me_resp.json()}"
        )

        # 3c. Blocked internal routes stay 404 over HTTPS
        for blocked_path in (
            "/api/v1/dalton/chat-uploads/sandbox-object",
            "/health",
            "/docs",
            "/redoc",
            "/openapi.json",
            "/metrics",
        ):
            bresp = _https_request("GET", "localhost", https_port, blocked_path, context=ssl_ctx)
            assert bresp.status == 404, (
                f"Expected 404 for {blocked_path} over HTTPS, got {bresp.status}"
            )

        # 3d. Plain HTTP on port 80 redirects to https://localhost:<https_port> and does NOT log ?token / Location
        redir_resp = _http_raw_request(
            "GET",
            http_port,
            f"/probe-redir?token={LOG_LEAK_TOKEN_SENTINEL}",
            host_header=f"localhost:{http_port}",
        )
        assert redir_resp.status in (301, 302, 308), (
            f"Expected HTTP->HTTPS redirect on :{http_port}, got {redir_resp.status}"
        )
        location = redir_resp.headers.get("location", "")
        expected_loc = f"https://localhost:{https_port}/probe-redir?token={LOG_LEAK_TOKEN_SENTINEL}"
        assert location == expected_loc, (
            f"Expected HTTP->HTTPS redirect location {expected_loc!r}, got {location!r}"
        )

        # Check edge logs to verify neither request>uri nor resp_headers>Location leaked the token
        time.sleep(0.5)
        edge_logs = _run_cmd(
            tls_context.compose_cmd("logs", "--no-color", "--tail=200", "edge"),
            cwd=ctx.work_dir,
            timeout=30,
        ).stdout
        assert LOG_LEAK_TOKEN_SENTINEL not in edge_logs, (
            "Edge access logs leaked redirect query token (check resp_headers>Location filter)!"
        )

        # 3e. Loopback boundary unchanged: edge host ports bound exclusively to 127.0.0.1,
        #     and internal data services publish 0 host ports.
        edge_bindings = _inspect_published_host_ips(_container_id(tls_context, "edge"))
        assert edge_bindings, "Expected published ports on edge container"
        for cport, host_ip, host_port in edge_bindings:
            assert host_ip == "127.0.0.1", (
                f"Loopback boundary violated on edge ({cport} -> {host_ip}:{host_port})"
            )
        for internal_svc in ("postgres", "redis", "minio", "backend"):
            svc_bindings = _inspect_published_host_ips(_container_id(tls_context, internal_svc))
            assert not svc_bindings, (
                f"Internal service {internal_svc!r} must not publish host ports: {svc_bindings}"
            )
    finally:
        ca_path.unlink(missing_ok=True)

    log(
        f"3/6 OK (internal CA HTTPS verified on localhost:{https_port}, HSTS, redirect :{https_port}, "
        "Location log redaction, header stripping, 404 blocks, and loopback boundary verified)."
    )
    return ca_pem, http_port, https_port


def _snapshot_table_counts(
    compose_cmd: list[str],
    cwd: Path,
    db_user: str,
    db_name: str,
    *,
    env: dict[str, str] | None = None,
) -> dict[str, int]:
    counts: dict[str, int] = {}
    for table in KEY_ROW_COUNT_TABLES:
        proc = subprocess.run(
            [
                *compose_cmd,
                "exec",
                "-T",
                "postgres",
                "psql",
                "-U",
                db_user,
                "-d",
                db_name,
                "-v",
                "ON_ERROR_STOP=1",
                "-Atqc",
                f"SELECT COUNT(*) FROM {table};",
            ],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        counts[table] = int(proc.stdout.strip())
    return counts


def _query_thread_row(
    compose_cmd: list[str],
    cwd: Path,
    db_user: str,
    db_name: str,
    thread_id: str,
    *,
    env: dict[str, str] | None = None,
) -> str:
    proc = subprocess.run(
        [
            *compose_cmd,
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            db_user,
            "-d",
            db_name,
            "-v",
            "ON_ERROR_STOP=1",
            "-Atqc",
            (
                "SELECT conversation_thread_id, workspace_id, user_id, title, current_status "
                f"FROM conversation_threads WHERE conversation_thread_id = '{thread_id}';"
            ),
        ],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return proc.stdout.strip()


def _count_minio_objects(
    compose_cmd: list[str],
    cwd: Path,
    *,
    env: dict[str, str] | None = None,
    bucket: str | None = None,
) -> int:
    script = (
        "import os, boto3\n"
        "from botocore.config import Config\n"
        "def _e(*ks, d=''):\n"
        "    for k in ks:\n"
        "        v = (os.getenv(k) or '').strip()\n"
        "        if v: return v\n"
        "    return d\n"
        "c = boto3.client('s3', endpoint_url=_e('DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL', d='http://minio:9000'), "
        "aws_access_key_id=_e('DALTON_CHAT_UPLOAD_STORAGE_ACCESS_KEY_ID', 'MINIO_ROOT_USER'), "
        "aws_secret_access_key=_e('DALTON_CHAT_UPLOAD_STORAGE_SECRET_ACCESS_KEY', 'MINIO_ROOT_PASSWORD'), "
        "region_name=_e('DALTON_CHAT_UPLOAD_STORAGE_REGION', d='us-east-1'), "
        "config=Config(signature_version='s3v4', s3={'addressing_style': 'path'}))\n"
        f"target_bucket = {bucket!r}\n"
        "if target_bucket is None:\n"
        "    target_bucket = _e('DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME', 'STORAGE_BUCKET_NAME', d='chat-uploads')\n"
        "total = 0\n"
        "for page in c.get_paginator('list_objects_v2').paginate(Bucket=target_bucket):\n"
        "    for entry in page.get('Contents', []):\n"
        "        if entry['Key'] != '.dalton-restore.json':\n"
        "            total += 1\n"
        "print(total)\n"
    )
    proc = subprocess.run(
        [*compose_cmd, "exec", "-T", "backend", "uv", "run", "--no-sync", "python", "-c", script],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    return int(proc.stdout.strip().splitlines()[-1])


def _backend_active_bucket(
    compose_cmd: list[str],
    cwd: Path,
    *,
    env: dict[str, str] | None = None,
) -> str:
    proc = subprocess.run(
        [
            *compose_cmd,
            "exec",
            "-T",
            "backend",
            "uv",
            "run",
            "--no-sync",
            "python",
            "-c",
            "import os; print(os.getenv('DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME', ''))",
        ],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return proc.stdout.strip().splitlines()[-1]


def _fetch_minio_object_sha_and_ct(
    compose_cmd: list[str],
    cwd: Path,
    bucket: str,
    object_key: str,
    *,
    env: dict[str, str] | None = None,
) -> tuple[str, str]:
    script = (
        "import hashlib, json, os, boto3\n"
        "from botocore.config import Config\n"
        "def _e(*ks, d=''):\n"
        "    for k in ks:\n"
        "        v = (os.getenv(k) or '').strip()\n"
        "        if v: return v\n"
        "    return d\n"
        "c = boto3.client('s3', endpoint_url=_e('DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL', d='http://minio:9000'), "
        "aws_access_key_id=_e('DALTON_CHAT_UPLOAD_STORAGE_ACCESS_KEY_ID', 'MINIO_ROOT_USER'), "
        "aws_secret_access_key=_e('DALTON_CHAT_UPLOAD_STORAGE_SECRET_ACCESS_KEY', 'MINIO_ROOT_PASSWORD'), "
        "region_name=_e('DALTON_CHAT_UPLOAD_STORAGE_REGION', d='us-east-1'), "
        "config=Config(signature_version='s3v4', s3={'addressing_style': 'path'}))\n"
        f"resp = c.get_object(Bucket={bucket!r}, Key={object_key!r})\n"
        "h = hashlib.sha256()\n"
        "for ch in resp['Body'].iter_chunks(chunk_size=1024 * 1024):\n"
        "    if ch: h.update(ch)\n"
        "resp['Body'].close()\n"
        "print(json.dumps({'sha256': h.hexdigest(), 'content_type': resp.get('ContentType') or ''}))\n"
    )
    proc = subprocess.run(
        [*compose_cmd, "exec", "-T", "backend", "uv", "run", "--no-sync", "python", "-c", script],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    return str(payload["sha256"]), str(payload["content_type"])


def check_backup_script(
    ctx: _lib.ComposeContext,
    backups_root: Path,
    passphrase_file: Path,
    ca_pem: bytes,
) -> Path:
    log("4/6 Verifying scripts/standalone/backup.sh (streaming hot backup, PBKDF2 manifest, retention)...")
    backup_script = ctx.work_dir / "scripts" / "standalone" / "backup.sh"
    compose_files_str = ":".join(str(p) for p in _tls_compose_files(ctx))
    project_name = os.environ["COMPOSE_PROJECT_NAME"]
    assert project_name, "COMPOSE_PROJECT_NAME must be set by run_checks.sh"

    # 4a. Backup without passphrase file -> plaintext .env MUST NOT be in backup dir
    _run_cmd(
        [
            "bash",
            str(backup_script),
            "--work-dir",
            str(ctx.work_dir),
            "--output-dir",
            str(backups_root),
            "--retain",
            "2",
            "--compose-files",
            compose_files_str,
            "--project-name",
            project_name,
        ],
        cwd=ctx.work_dir,
        redact_env=ctx.env,
        timeout=300,
    )
    dirs_after_1 = sorted(p for p in backups_root.glob("dalton-backup-*") if p.is_dir())
    assert len(dirs_after_1) == 1, f"Expected 1 backup dir, got {dirs_after_1}"
    b1 = dirs_after_1[0]
    assert not (b1 / ".env").exists(), "Plaintext .env must NEVER be placed in backup dir!"
    assert not (b1 / "env.enc").exists(), "env.enc should not exist without passphrase file!"
    m1 = json.loads((b1 / "manifest.json").read_text(encoding="utf-8"))
    assert m1["env_backup"] == "excluded", f"Expected env_backup='excluded', got {m1}"
    assert m1.get("compose_project") == project_name, (
        f"Expected manifest compose_project={project_name!r}, got {m1.get('compose_project')!r}"
    )

    time.sleep(1.1)

    # 4b. Second unencrypted backup (to exercise --retain 2 pruning on run 3)
    _run_cmd(
        [
            "bash",
            str(backup_script),
            "--work-dir",
            str(ctx.work_dir),
            "--output-dir",
            str(backups_root),
            "--retain",
            "2",
            "--compose-files",
            compose_files_str,
            "--project-name",
            project_name,
        ],
        cwd=ctx.work_dir,
        redact_env=ctx.env,
        timeout=300,
    )
    time.sleep(1.1)

    # 4c. Third backup WITH --env-passphrase-file and --retain 2 -> prunes oldest, keeps 2
    proc3 = _run_cmd(
        [
            "bash",
            str(backup_script),
            "--work-dir",
            str(ctx.work_dir),
            "--output-dir",
            str(backups_root),
            "--retain",
            "2",
            "--env-passphrase-file",
            str(passphrase_file),
            "--compose-files",
            compose_files_str,
            "--project-name",
            project_name,
        ],
        cwd=ctx.work_dir,
        redact_env=ctx.env,
        timeout=300,
    )
    dirs_after_3 = sorted(p for p in backups_root.glob("dalton-backup-*") if p.is_dir())
    assert len(dirs_after_3) == 2, (
        f"Expected --retain 2 to keep exactly 2 backups, got {len(dirs_after_3)}: {dirs_after_3}"
    )
    latest_backup = dirs_after_3[-1]

    for fname in ("postgres.dump", "minio-objects.tar.gz", "caddy-data.tar.gz", "env.enc", "manifest.json", "SHA256SUMS"):
        fpath = latest_backup / fname
        assert fpath.is_file() and fpath.stat().st_size > 0, f"Missing or empty backup file: {fpath}"
    assert not (latest_backup / ".env").exists(), "Plaintext .env must NEVER be in backup dir!"

    manifest = json.loads((latest_backup / "manifest.json").read_text(encoding="utf-8"))
    expected_up, expected_da = ctx.get_alembic_heads()
    assert manifest["env_backup"] == "encrypted", f"Unexpected env_backup: {manifest}"
    enc_meta = manifest.get("env_encryption") or {}
    assert enc_meta.get("kdf") == "pbkdf2" and int(enc_meta.get("iterations", 0)) >= 100000, (
        f"manifest.json missing PBKDF2 params: {manifest}"
    )
    assert manifest["database"]["alembic_upstream"] == expected_up
    assert manifest["database"]["alembic_dalton"] == expected_da
    assert manifest["database"]["toc_entries"] > 0
    assert manifest["minio"]["object_count"] >= 1
    assert manifest["caddy"]["file_count"] >= 1

    # Confirm Caddy root CA certificate is actually inside caddy-data.tar.gz
    expected_ca_sha = hashlib.sha256(ca_pem).hexdigest()
    found_ca_sha = None
    with tarfile.open(latest_backup / "caddy-data.tar.gz", "r:gz") as tf:
        for member in tf.getmembers():
            norm = member.name.lstrip("./")
            if norm == "caddy/pki/authorities/local/root.crt":
                fp = tf.extractfile(member)
                assert fp is not None
                found_ca_sha = hashlib.sha256(fp.read()).hexdigest()
                break
    assert found_ca_sha == expected_ca_sha, (
        f"Caddy root.crt missing or mismatched in backup: {found_ca_sha!r} != {expected_ca_sha!r}"
    )

    # Confirm zero plaintext secrets appear in manifest.json, SHA256SUMS, env.enc, or stdout/stderr
    current_env = _lib.load_env_file(ctx.work_dir / ".env")
    check_texts = [
        (latest_backup / "manifest.json").read_text(encoding="utf-8"),
        (latest_backup / "SHA256SUMS").read_text(encoding="utf-8"),
        proc3.stdout or "",
        proc3.stderr or "",
    ]
    env_enc_bytes = (latest_backup / "env.enc").read_bytes()
    for secret_key in _lib.SECRET_ENV_KEYS:
        secret_val = (current_env.get(secret_key) or "").strip()
        if len(secret_val) < 12:
            continue
        for blob in check_texts:
            assert secret_val not in blob, f"Backup leaked plaintext {secret_key}!"
        assert secret_val.encode("utf-8") not in env_enc_bytes, (
            f"Encrypted env.enc contains plaintext {secret_key}!"
        )

    # 4d. Uppercase COMPOSE_PROJECT_NAME in .env (stack running under its lowercased name):
    #     backup.sh WITHOUT --project-name must lowercase .env's project name, validate it,
    #     ignore shell COMPOSE_PROJECT_NAME, and succeed against the live stack.
    if project_name.startswith("dalton-core"):
        mixed_case_project = "Dalton-Core" + project_name[len("dalton-core"):]
    else:
        mixed_case_project = "".join(
            ch.upper() if idx == 0 else ch for idx, ch in enumerate(project_name)
        )
        if mixed_case_project == project_name:
            for idx, ch in enumerate(project_name):
                if ch.isalpha():
                    mixed_case_project = project_name[:idx] + ch.upper() + project_name[idx + 1:]
                    break
    assert mixed_case_project.lower() == project_name
    env_file = ctx.work_dir / ".env"
    saved_env_bytes_4d = env_file.read_bytes()
    upper_env_text = _rewrite_env_keys(
        saved_env_bytes_4d.decode("utf-8"),
        {"COMPOSE_PROJECT_NAME": mixed_case_project},
    )
    poison_shell_env = os.environ.copy()
    poison_shell_env["COMPOSE_PROJECT_NAME"] = "wrong_shell_project_must_be_ignored"
    try:
        env_file.write_text(upper_env_text, encoding="utf-8")
        os.chmod(env_file, 0o600)
        with tempfile.TemporaryDirectory(prefix="b6-upper-proj-backup-") as upper_bak_tmp:
            upper_bak_root = Path(upper_bak_tmp)
            _run_cmd(
                [
                    "bash",
                    str(backup_script),
                    "--work-dir",
                    str(ctx.work_dir),
                    "--output-dir",
                    str(upper_bak_root),
                    "--retain",
                    "1",
                    "--compose-files",
                    compose_files_str,
                ],
                cwd=ctx.work_dir,
                env=poison_shell_env,
                redact_env=ctx.env,
                timeout=300,
            )
            upper_dirs = sorted(p for p in upper_bak_root.glob("dalton-backup-*") if p.is_dir())
            assert len(upper_dirs) == 1, f"Expected 1 backup dir for uppercase .env project, got {upper_dirs}"
            upper_manifest = json.loads((upper_dirs[0] / "manifest.json").read_text(encoding="utf-8"))
            assert upper_manifest.get("compose_project") == project_name, (
                f"Expected backup.sh to normalize .env COMPOSE_PROJECT_NAME={mixed_case_project!r} "
                f"to {project_name!r}, got {upper_manifest.get('compose_project')!r}"
            )
    finally:
        env_file.write_bytes(saved_env_bytes_4d)
        os.chmod(env_file, 0o600)

    log(
        f"4/6 OK (backup={latest_backup.name}, db_toc={manifest['database']['toc_entries']}, "
        f"minio_objects={manifest['minio']['object_count']}, caddy_files={manifest['caddy']['file_count']}, "
        f"retention=2 & uppercase .env project ({mixed_case_project} -> {project_name}) verified, 0 secret leaks)."
    )
    return latest_backup


_RESTORE_STAGE_FILES: tuple[str, ...] = (
    "docker-compose.yml",
    "docker-compose.core.yml",
    "Dockerfile.sandbox",
    "agent_config.yaml",
    "agent_config.core.yaml",
    "config.yaml",
    "config.core.yaml",
    ".env.example",
    ".env.core.example",
    ".release_git_sha",
    "src/__init__.py",
    "src/dalton/__init__.py",
    "src/dalton/pg_config.py",
    "src/dalton/storage_bucket_rules.py",
    "scripts/dalton/sql/personal_integrations_restore_reset.sql",
)

_RESTORE_STAGE_DIRS: tuple[str, ...] = (
    "deploy/standalone",
    "scripts/standalone",
)


def _extract_release_tar_into(release_tar: Path, dst_dir: Path) -> None:
    """Extract a packaged release tarball into ``dst_dir`` (matching customer empty-host restore)."""
    dst_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="b6-release-stage-", dir=str(dst_dir.parent)) as stage:
        stage_path = Path(stage)
        _run_cmd(
            ["tar", "-xzf", str(release_tar), "-C", str(stage_path)],
            cwd=stage_path,
            timeout=120,
        )
        if (stage_path / "docker-compose.core.yml").is_file():
            release_src = stage_path
        else:
            top_dirs = [p for p in stage_path.iterdir() if p.is_dir()]
            assert len(top_dirs) == 1 and (top_dirs[0] / "docker-compose.core.yml").is_file(), (
                f"Invalid release tarball {release_tar}: docker-compose.core.yml not found at archive root"
            )
            release_src = top_dirs[0]
        if release_src == stage_path:
            dst_dir.mkdir(parents=True, exist_ok=True)
            for item in stage_path.iterdir():
                shutil.move(str(item), str(dst_dir / item.name))
        else:
            if dst_dir.exists():
                shutil.rmtree(dst_dir)
            shutil.move(str(release_src), str(dst_dir))


def _prepare_clean_restore_dir(
    src_work_dir: Path,
    dst_dir: Path,
    *,
    release_tar: Path | None = None,
) -> None:
    """Prepare a clean empty-host deployment directory (no .env, no backups, no ci-artifacts).

    Customers restore on a clean host by unpacking the full release tarball
    (``STANDALONE-DEPLOY.md`` §6.2). When ``release_tar`` is provided, unpack it directly
    into ``dst_dir``; otherwise copy the release files/directories required by
    ``restore.sh`` (including ``src/dalton/pg_config.py`` and
    ``scripts/dalton/sql/personal_integrations_restore_reset.sql``) from ``src_work_dir``.
    """
    if release_tar is not None:
        _extract_release_tar_into(release_tar, dst_dir)
        return

    dst_dir.mkdir(parents=True, exist_ok=True)
    for rel_file in _RESTORE_STAGE_FILES:
        src = src_work_dir / rel_file
        if src.is_file():
            target = dst_dir / rel_file
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
    for rel_dir in _RESTORE_STAGE_DIRS:
        src = src_work_dir / rel_dir
        dst = dst_dir / rel_dir
        if src.is_dir():
            shutil.copytree(src, dst, dirs_exist_ok=True)


def _rewrite_env_keys(raw_env: str, overrides: dict[str, str]) -> str:
    """Replace or append KEY=VAL lines in a `.env` file while preserving all other entries."""
    replaced: set[str] = set()
    out: list[str] = []
    for line in raw_env.splitlines(keepends=True):
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            key_part = stripped.removeprefix("export ").strip()
            for sep in ("=", ":"):
                if sep in key_part:
                    k = key_part.split(sep, 1)[0].strip()
                    if k in overrides:
                        if k not in replaced:
                            out.append(f"{k}={overrides[k]}\n")
                            replaced.add(k)
                        break
            else:
                out.append(line)
            continue
        out.append(line)
    if out and not out[-1].endswith("\n"):
        out[-1] = out[-1] + "\n"
    for k, v in overrides.items():
        if k not in replaced:
            out.append(f"{k}={v}\n")
    return "".join(out)


def _make_isolated_restore_backup(
    src_backup_dir: Path,
    dst_backup_dir: Path,
    src_env_path: Path,
    passphrase_file: Path,
    overrides: dict[str, str],
) -> None:
    """Verify original env.enc decrypts to src_env_path, then create a parallel-safe backup copy.

    Because `restore.sh` strictly reads `.env` and runs `env -u` on all `.env` keys before every
    `docker compose` call, running a restored stack alongside the still-live source stack in CI
    requires isolated project name / subnet / ports inside `env.enc` itself while keeping
    `postgres.dump`, `minio-objects.tar.gz`, `caddy-data.tar.gz`, and all secrets identical.
    """
    manifest = json.loads((src_backup_dir / "manifest.json").read_text(encoding="utf-8"))
    enc = manifest.get("env_encryption") or {}
    cipher = str(enc.get("cipher") or "aes-256-cbc")
    digest = str(enc.get("digest") or "sha256")
    iters = str(int(enc.get("iterations") or 600000))

    decrypted = subprocess.check_output(
        [
            "openssl",
            "enc",
            "-d",
            f"-{cipher}",
            "-pbkdf2",
            "-md",
            digest,
            "-iter",
            iters,
            "-in",
            str(src_backup_dir / "env.enc"),
            "-pass",
            f"file:{passphrase_file}",
        ],
        timeout=30,
    )
    assert decrypted == src_env_path.read_bytes(), (
        "Decrypted env.enc from backup does not match source .env byte-for-byte!"
    )

    shutil.copytree(src_backup_dir, dst_backup_dir)
    isolated_env_text = _rewrite_env_keys(decrypted.decode("utf-8"), overrides)
    plain_tmp = dst_backup_dir / ".isolated.plain.tmp"
    try:
        plain_tmp.write_text(isolated_env_text, encoding="utf-8")
        os.chmod(plain_tmp, 0o600)
        subprocess.run(
            [
                "openssl",
                "enc",
                f"-{cipher}",
                "-pbkdf2",
                "-md",
                digest,
                "-iter",
                iters,
                "-salt",
                "-in",
                str(plain_tmp),
                "-out",
                str(dst_backup_dir / "env.enc"),
                "-pass",
                f"file:{passphrase_file}",
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
        os.chmod(dst_backup_dir / "env.enc", 0o600)
    finally:
        plain_tmp.unlink(missing_ok=True)

    # Refresh env.enc entry in SHA256SUMS while keeping all other artifact digests intact.
    new_env_sha = hashlib.sha256((dst_backup_dir / "env.enc").read_bytes()).hexdigest()
    sums_path = dst_backup_dir / "SHA256SUMS"
    new_lines: list[str] = []
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        if line.endswith("  env.enc"):
            new_lines.append(f"{new_env_sha}  env.enc")
        else:
            new_lines.append(line)
    sums_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    os.chmod(sums_path, 0o600)


def _list_project_container_volumes(
    compose_cmd: list[str],
    cwd: Path,
    *,
    env: dict[str, str] | None = None,
) -> list[str]:
    """Mirror the manual step: resolve actual mounted volume names from this project's containers."""
    cids = [
        line.strip()
        for line in subprocess.check_output(
            [*compose_cmd, "ps", "-aq"],
            cwd=str(cwd),
            env=env,
            text=True,
            timeout=30,
        ).splitlines()
        if line.strip()
    ]
    if not cids:
        return []
    out = subprocess.check_output(
        [
            "docker",
            "inspect",
            "--format",
            '{{range .Mounts}}{{if eq .Type "volume"}}{{.Name}}{{"\\n"}}{{end}}{{end}}',
            *cids,
        ],
        text=True,
        timeout=30,
    )
    return sorted({line.strip() for line in out.splitlines() if line.strip()})


def _verify_restored_data(
    restore_compose_cmd: list[str],
    restore_dir: Path,
    restore_env: dict[str, str],
    restore_https_port: int,
    ssl_ctx: ssl.SSLContext,
    db_user: str,
    db_name: str,
    orig_counts: dict[str, int],
    orig_thread_row: str,
    orig_minio_count: int,
    sentinel: dict[str, str],
    *,
    auth_headers: dict[str, str] | None = None,
) -> None:
    """Assert restored DB row counts, known thread + SSE replay, and MinIO object SHA-256."""
    restored_counts = _snapshot_table_counts(
        restore_compose_cmd, restore_dir, db_user, db_name, env=restore_env
    )
    assert restored_counts == orig_counts, (
        f"Restored table row counts mismatch!\n  original={orig_counts}\n  restored={restored_counts}"
    )
    restored_thread_row = _query_thread_row(
        restore_compose_cmd, restore_dir, db_user, db_name, sentinel["thread_id"], env=restore_env
    )
    assert restored_thread_row == orig_thread_row, (
        f"Restored known thread row mismatch: {restored_thread_row!r} != {orig_thread_row!r}"
    )

    ws_resp = _https_request(
        "GET",
        "localhost",
        restore_https_port,
        "/api/v1/workspaces",
        context=ssl_ctx,
        headers=auth_headers,
    )
    assert ws_resp.status == 200, f"Restored GET /workspaces failed: {ws_resp.status}"
    ws_payload = ws_resp.json()
    ws_list = ws_payload if isinstance(ws_payload, list) else ws_payload.get("workspaces", [])
    ws_ids = {w.get("workspace_id") for w in ws_list if isinstance(w, dict)}
    assert sentinel["workspace_id"] in ws_ids, (
        f"Restored /workspaces missing sentinel workspace {sentinel['workspace_id']!r}: {ws_ids}"
    )

    replay_resp = _https_request(
        "GET",
        "localhost",
        restore_https_port,
        f"/api/v1/threads/{sentinel['thread_id']}/messages/replay",
        context=ssl_ctx,
        headers=auth_headers,
    )
    assert replay_resp.status == 200, (
        f"Restored thread replay failed: {replay_resp.status} {replay_resp.text[:300]}"
    )
    restored_replay_events = _parse_sse_bytes(replay_resp.body)
    assert "replay_done" in [e.event for e in restored_replay_events], (
        "Restored thread replay missing replay_done event"
    )
    restored_replay_text = _lib.extract_assistant_text(restored_replay_events).strip()
    assert restored_replay_text == sentinel["replay_text"], (
        f"Restored replay text mismatch!\n"
        f"  expected={sentinel['replay_text']!r}\n  got={restored_replay_text!r}"
    )

    restored_minio_count = _count_minio_objects(
        restore_compose_cmd, restore_dir, env=restore_env, bucket=sentinel["bucket"]
    )
    assert restored_minio_count == orig_minio_count, (
        f"Restored MinIO object count mismatch in {sentinel['bucket']!r}: "
        f"{restored_minio_count} != {orig_minio_count}"
    )
    got_sha, got_ct = _fetch_minio_object_sha_and_ct(
        restore_compose_cmd,
        restore_dir,
        sentinel["bucket"],
        sentinel["object_key"],
        env=restore_env,
    )
    assert got_sha == sentinel["payload_sha"], (
        f"Sentinel object SHA-256 mismatch: {got_sha!r} != {sentinel['payload_sha']!r}"
    )
    assert got_ct == "text/plain", (
        f"Sentinel object ContentType not preserved: got {got_ct!r}, expected 'text/plain'"
    )


def check_restore_on_clean_stack(
    ctx: _lib.ComposeContext,
    backup_dir: Path,
    passphrase_file: Path,
    sentinel: dict[str, str],
    orig_ca_pem: bytes,
) -> None:
    log("5/6 Verifying scripts/standalone/restore.sh (empty-instance restore, non-empty refusal, manual down -v + re-restore)...")
    orig_counts = _snapshot_table_counts(ctx.compose_cmd(), ctx.work_dir, ctx.db_user, ctx.db_name)
    orig_thread_row = _query_thread_row(
        ctx.compose_cmd(), ctx.work_dir, ctx.db_user, ctx.db_name, sentinel["thread_id"]
    )
    assert orig_thread_row, f"Known thread {sentinel['thread_id']!r} not found in source DB"
    orig_minio_count = _count_minio_objects(ctx.compose_cmd(), ctx.work_dir)
    orig_ca_sha = hashlib.sha256(orig_ca_pem).hexdigest()

    restore_project = f"dalton_b6_restore_{os.getpid()}"
    restore_edge_port = 18088
    restore_http_port = 18180
    restore_https_port = 18543

    with tempfile.TemporaryDirectory(prefix="b6-restore-stack-") as tmpdir:
        tmp_root = Path(tmpdir)
        restore_dir = tmp_root / "stack"
        restore_backup_dir = tmp_root / "backup-isolated"
        env_release_tar = os.environ.get("STANDALONE_RELEASE_TAR", "").strip()
        release_tar = Path(env_release_tar) if env_release_tar else None
        if release_tar is not None:
            assert release_tar.is_file(), f"STANDALONE_RELEASE_TAR does not exist: {release_tar}"
        _prepare_clean_restore_dir(ctx.work_dir, restore_dir, release_tar=release_tar)
        assert not (restore_dir / ".env").exists(), "Restore target dir should start without .env"

        restore_owner_secret = (
            _lib.oss_owner_headers(ctx).get(_lib.OWNER_HEADER_NAME)
            or secrets.token_hex(32)
        )
        restore_auth_headers = _lib.oss_owner_headers(owner_secret=restore_owner_secret)
        restore_redact_env = {**ctx.env, _lib.OWNER_SECRET_ENV_KEY: restore_owner_secret}
        isolated_overrides = {
            "COMPOSE_PROJECT_NAME": restore_project,
            "SANDBOX_DOCKER_NETWORK": f"{restore_project}_sandbox",
            "DALTON_CORE_INTERNAL_SUBNET": "172.31.251.0/24",
            "DALTON_EDGE_PORT": str(restore_edge_port),
            "DALTON_EDGE_HTTP_PORT": str(restore_http_port),
            "DALTON_EDGE_HTTPS_PORT": str(restore_https_port),
            "DALTON_AUTH_MODE": "oss",
            "DALTON_ALLOW_DEV_OSS_AUTH": "1",
            "HOST_MODE": "oss",
            _lib.OWNER_SECRET_ENV_KEY: restore_owner_secret,
        }
        _make_isolated_restore_backup(
            backup_dir,
            restore_backup_dir,
            ctx.work_dir / ".env",
            passphrase_file,
            isolated_overrides,
        )

        restore_compose_files = (
            f"{restore_dir / 'docker-compose.yml'}:"
            f"{restore_dir / 'docker-compose.core.yml'}:"
            f"{restore_dir / 'deploy' / 'standalone' / 'docker-compose.tls.yml'}"
        )
        # Environment for our direct `docker compose` assertions on the restored stack
        # (omit LANGALPHA_OWNER_SECRET from shell env; backend reads it from decrypted .env).
        restore_env = os.environ.copy()
        restore_env.pop(_lib.OWNER_SECRET_ENV_KEY, None)
        restore_env.update(
            {k: v for k, v in isolated_overrides.items() if k != _lib.OWNER_SECRET_ENV_KEY}
        )
        # Poisoned shell env passed to `restore.sh` to verify `env -u` isolates `.env` from shell exports
        restore_sh_env = os.environ.copy()
        restore_sh_env.pop(_lib.OWNER_SECRET_ENV_KEY, None)
        restore_sh_env.update(
            {
                "COMPOSE_PROJECT_NAME": "wrong_shell_project_must_be_ignored",
                "DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME": "wrong-shell-bucket-must-be-ignored",
                "DALTON_EDGE_HTTPS_PORT": "19999",
            }
        )
        restore_compose_cmd = [
            "docker",
            "compose",
            "-p",
            restore_project,
            "--project-directory",
            str(restore_dir),
            "-f",
            str(restore_dir / "docker-compose.yml"),
            "-f",
            str(restore_dir / "docker-compose.core.yml"),
            "-f",
            str(restore_dir / "deploy" / "standalone" / "docker-compose.tls.yml"),
        ]

        try:
            # 5a. Restore onto the brand-new empty stack (decrypting env.enc atomically);
            #     an in-progress 'uploading' record is present in the snapshot and MUST be
            #     converged to 'aborted' by reconcile-restored-inflight-states before
            #     object verification and service startup.
            restore_5a_proc = _run_cmd(
                [
                    "bash",
                    str(restore_dir / "scripts" / "standalone" / "restore.sh"),
                    "--backup-dir",
                    str(restore_backup_dir),
                    "--work-dir",
                    str(restore_dir),
                    "--compose-files",
                    restore_compose_files,
                    "--env-passphrase-file",
                    str(passphrase_file),
                    "--skip-edge-build",
                ],
                cwd=restore_dir,
                env=restore_sh_env,
                redact_env=ctx.env,
                timeout=360,
            )
            restore_5a_stdout = restore_5a_proc.stdout or ""
            assert re.search(r'"chat_uploads_aborted"\s*:\s*1\b', restore_5a_stdout), (
                "Expected restore.sh (reconcile-restored-inflight-states) to converge 1 "
                "in-progress 'uploading' chat upload record (chat_uploads_aborted=1), "
                f"got stdout:\n{restore_5a_stdout[-1200:]}"
            )
            restored_env_file = restore_dir / ".env"
            assert restored_env_file.is_file(), "restore.sh did not write .env"
            assert (restored_env_file.stat().st_mode & 0o777) == 0o600, (
                f"Restored .env permissions should be 0600, got {oct(restored_env_file.stat().st_mode & 0o777)}"
            )
            assert not list(restore_dir.glob(".env.tmp-*")), (
                "restore.sh left behind temporary .env.tmp-* file(s)"
            )
            uploading_restored_state = subprocess.check_output(
                [
                    *restore_compose_cmd,
                    "--env-file",
                    str(restored_env_file),
                    "exec",
                    "-T",
                    "postgres",
                    "psql",
                    "-U",
                    ctx.db_user,
                    "-d",
                    ctx.db_name,
                    "-Atqc",
                    f"SELECT state FROM dalton_chat_file_uploads WHERE upload_id = '{sentinel['uploading_id']}';",
                ],
                cwd=str(restore_dir),
                env=restore_env,
                text=True,
                timeout=30,
            ).strip()
            assert uploading_restored_state == "aborted", (
                f"Expected in-progress upload {sentinel['uploading_id']} to be converged to 'aborted' "
                f"after restore, got {uploading_restored_state!r}"
            )
            restored_bucket = _lib.load_env_file(restored_env_file).get(
                "DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME", ""
            )
            assert restored_bucket == sentinel["bucket"], (
                f"Expected restore.sh to preserve original bucket {sentinel['bucket']!r}, got {restored_bucket!r}"
            )
            assert _backend_active_bucket(restore_compose_cmd, restore_dir, env=restore_env) == sentinel["bucket"], (
                f"Running backend bucket does not match original bucket {sentinel['bucket']!r}"
            )

            # Confirm the restored postgres container is distinct from the source stack
            orig_pg_cid = _container_id(ctx, "postgres")
            restored_pg_cid = (
                subprocess.check_output(
                    [*restore_compose_cmd, "ps", "-q", "postgres"],
                    cwd=str(restore_dir),
                    env=restore_env,
                    text=True,
                    timeout=30,
                )
                .strip()
                .splitlines()[0]
            )
            assert restored_pg_cid and restored_pg_cid != orig_pg_cid, (
                f"Restored postgres container must be distinct from source ({restored_pg_cid} vs {orig_pg_cid})"
            )

            restored_ca_pem = _wait_for_caddy_internal_ca(
                restore_compose_cmd, restore_dir, env=restore_env, timeout=60.0
            )
            restored_ca_sha = hashlib.sha256(restored_ca_pem).hexdigest()
            assert restored_ca_sha == orig_ca_sha, (
                f"Restored Caddy CA root.crt SHA-256 mismatch: {restored_ca_sha} != {orig_ca_sha}"
            )

            with tempfile.NamedTemporaryFile(prefix="b6-restored-ca-", suffix=".crt", delete=False) as fp:
                fp.write(restored_ca_pem)
                restored_ca_path = Path(fp.name)
            try:
                ssl_ctx = ssl.create_default_context(cafile=str(restored_ca_path))
                ssl_ctx.check_hostname = True
                ssl_ctx.verify_mode = ssl.CERT_REQUIRED

                _wait_for_https_ready(
                    "localhost", restore_https_port, "/api/v1/auth/cli", context=ssl_ctx, timeout=90.0
                )

                _verify_restored_data(
                    restore_compose_cmd,
                    restore_dir,
                    restore_env,
                    restore_https_port,
                    ssl_ctx,
                    ctx.db_user,
                    ctx.db_name,
                    orig_counts,
                    orig_thread_row,
                    orig_minio_count,
                    sentinel,
                    auth_headers=restore_auth_headers,
                )
                log("5a OK (clean empty-instance restore verified: row counts, known thread replay, MinIO SHA-256, Caddy CA).")

                # 5b. Non-empty instance guard: re-running restore.sh MUST be refused,
                #     point to STANDALONE-DEPLOY.md (`down -v`), and leave the instance serving HTTPS 200.
                guard_proc = _run_cmd(
                    [
                        "bash",
                        str(restore_dir / "scripts" / "standalone" / "restore.sh"),
                        "--backup-dir",
                        str(restore_backup_dir),
                        "--work-dir",
                        str(restore_dir),
                        "--compose-files",
                        restore_compose_files,
                        "--project-name",
                        restore_project,
                        "--skip-edge-build",
                    ],
                    cwd=restore_dir,
                    env=restore_sh_env,
                    check=False,
                    redact_env=restore_redact_env,
                    timeout=120,
                )
                assert guard_proc.returncode != 0, (
                    "restore.sh MUST refuse to restore into a non-empty instance!"
                )
                guard_stderr = guard_proc.stderr or ""
                assert "NOT empty" in guard_stderr, (
                    f"Non-empty refusal stderr must contain refusal reason, got:\n{guard_stderr[-800:]}"
                )
                assert "STANDALONE-DEPLOY.md" in guard_stderr and "down -v" in guard_stderr, (
                    f"Non-empty refusal stderr should point to manual steps in STANDALONE-DEPLOY.md (down -v), got:\n{guard_stderr[-800:]}"
                )
                still_live = _https_request(
                    "GET", "localhost", restore_https_port, "/api/v1/auth/cli", context=ssl_ctx
                )
                assert still_live.status == 200, (
                    f"Restored instance stopped serving after refused restore: HTTP {still_live.status}"
                )
                still_ws = _https_request(
                    "GET",
                    "localhost",
                    restore_https_port,
                    "/api/v1/workspaces",
                    context=ssl_ctx,
                    headers=restore_auth_headers,
                )
                assert still_ws.status == 200, (
                    f"Restored instance /workspaces failed after refused restore: HTTP {still_ws.status}"
                )
                log("5b OK (non-empty instance refused with manual link on stderr and remained live).")

                # 5b2. Explicit --project-name overrides both .env COMPOSE_PROJECT_NAME and shell env.
                saved_env_for_proj = restored_env_file.read_text(encoding="utf-8")
                restored_env_file.write_text(
                    _rewrite_env_keys(
                        saved_env_for_proj,
                        {"COMPOSE_PROJECT_NAME": "wrong_env_project_must_be_overridden"},
                    ),
                    encoding="utf-8",
                )
                os.chmod(restored_env_file, 0o600)
                try:
                    explicit_proj_proc = _run_cmd(
                        [
                            "bash",
                            str(restore_dir / "scripts" / "standalone" / "restore.sh"),
                            "--backup-dir",
                            str(restore_backup_dir),
                            "--work-dir",
                            str(restore_dir),
                            "--compose-files",
                            restore_compose_files,
                            "--project-name",
                            restore_project,
                            "--skip-edge-build",
                        ],
                        cwd=restore_dir,
                        env=restore_sh_env,
                        check=False,
                        redact_env=ctx.env,
                        timeout=120,
                    )
                    assert explicit_proj_proc.returncode != 0, (
                        "restore.sh --project-name should target the running non-empty restore_project and refuse!"
                    )
                    ep_stderr = explicit_proj_proc.stderr or ""
                    assert "NOT empty" in ep_stderr, (
                        f"Expected --project-name to inspect non-empty {restore_project!r}, got:\n{ep_stderr[-800:]}"
                    )
                    assert f"label=com.docker.compose.project={restore_project}" in ep_stderr, (
                        f"Expected stderr to reference explicit project {restore_project!r}, got:\n{ep_stderr[-800:]}"
                    )
                    assert "wrong_env_project_must_be_overridden" not in ep_stderr, (
                        f"restore.sh used .env project instead of --project-name:\n{ep_stderr[-800:]}"
                    )
                    assert "wrong_shell_project_must_be_ignored" not in ep_stderr, (
                        f"restore.sh used shell project instead of --project-name:\n{ep_stderr[-800:]}"
                    )
                finally:
                    restored_env_file.write_text(saved_env_for_proj, encoding="utf-8")
                    os.chmod(restored_env_file, 0o600)
                log("5b2 OK (explicit --project-name overrides both .env and shell COMPOSE_PROJECT_NAME).")

                # 5c. Follow manual §6.2 steps: mutate live data, inspect full project volume list
                #     via `docker volume ls --filter label=com.docker.compose.project=...`, and run `down -v`.
                extra_ws = _https_request(
                    "POST",
                    "localhost",
                    restore_https_port,
                    "/api/v1/workspaces",
                    context=ssl_ctx,
                    headers=restore_auth_headers,
                    json_body={"name": "b6-pre-down-v-ws"},
                )
                assert extra_ws.status == 201, f"Failed to create extra workspace before down -v: {extra_ws.status}"

                project_vols = _list_project_container_volumes(
                    restore_compose_cmd, restore_dir, env=restore_env
                )
                assert project_vols, "Expected project containers to report mounted Docker volumes"
                labeled_vols = sorted(
                    v.strip()
                    for v in subprocess.check_output(
                        [
                            "docker",
                            "volume",
                            "ls",
                            "-q",
                            "--filter",
                            f"label=com.docker.compose.project={restore_project}",
                        ],
                        text=True,
                        timeout=30,
                    ).splitlines()
                    if v.strip()
                )
                assert set(project_vols).issubset(set(labeled_vols)), (
                    f"Project volume label filter missed mounted volumes: mounted={project_vols}, labeled={labeled_vols}"
                )
                assert all(v.startswith(f"{restore_project}_") for v in labeled_vols), (
                    f"Unexpected volume names outside project {restore_project!r}: {labeled_vols}"
                )

                _run_cmd(
                    [*restore_compose_cmd, "--env-file", str(restored_env_file), "down", "-v"],
                    cwd=restore_dir,
                    env=restore_env,
                    redact_env=ctx.env,
                    timeout=120,
                )

                # 5d. Bucket name mismatch guard: changing the chat upload bucket in target .env
                #     must cause restore.sh to refuse BEFORE writing any data.
                saved_env_text = restored_env_file.read_text(encoding="utf-8")
                mismatched_env_text = _rewrite_env_keys(
                    saved_env_text,
                    {"DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME": "mismatched-bucket-b6-ci"},
                )
                restored_env_file.write_text(mismatched_env_text, encoding="utf-8")
                os.chmod(restored_env_file, 0o600)
                try:
                    bucket_mismatch_proc = _run_cmd(
                        [
                            "bash",
                            str(restore_dir / "scripts" / "standalone" / "restore.sh"),
                            "--backup-dir",
                            str(restore_backup_dir),
                            "--work-dir",
                            str(restore_dir),
                            "--compose-files",
                            restore_compose_files,
                            "--project-name",
                            restore_project,
                            "--skip-edge-build",
                        ],
                        cwd=restore_dir,
                        env=restore_sh_env,
                        check=False,
                        redact_env=ctx.env,
                        timeout=120,
                    )
                    assert bucket_mismatch_proc.returncode != 0, (
                        "restore.sh MUST refuse when target .env bucket name mismatches backup manifest!"
                    )
                    bm_stderr = bucket_mismatch_proc.stderr or ""
                    assert "bucket" in bm_stderr.lower() and "--replace-env" in bm_stderr, (
                        f"Bucket mismatch refusal should explain mismatch and mention --replace-env, got:\n{bm_stderr[-800:]}"
                    )
                finally:
                    restored_env_file.write_text(saved_env_text, encoding="utf-8")
                    os.chmod(restored_env_file, 0o600)
                log("5d OK (bucket name mismatch in target .env refused before writing data).")

                # 5d2. Effective backend Compose config guard: keeping .env bucket matching the backup
                #      but adding an extra compose file that overrides `backend`'s bucket MUST be refused
                #      before writing any data (compose config --format json is authoritative).
                override_bucket = "overridden-backend-bucket-b6-ci"
                override_compose = tmp_root / "docker-compose.override-backend-bucket.yml"
                override_compose.write_text(
                    "services:\n"
                    "  backend:\n"
                    "    environment:\n"
                    f"      DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME: {override_bucket}\n",
                    encoding="utf-8",
                )
                override_proc = _run_cmd(
                    [
                        "bash",
                        str(restore_dir / "scripts" / "standalone" / "restore.sh"),
                        "--backup-dir",
                        str(restore_backup_dir),
                        "--work-dir",
                        str(restore_dir),
                        "--compose-files",
                        f"{restore_compose_files}:{override_compose}",
                        "--project-name",
                        restore_project,
                        "--skip-edge-build",
                    ],
                    cwd=restore_dir,
                    env=restore_sh_env,
                    check=False,
                    redact_env=ctx.env,
                    timeout=120,
                )
                assert override_proc.returncode != 0, (
                    "restore.sh MUST refuse when an extra compose file overrides backend's bucket name!"
                )
                ov_stderr = override_proc.stderr or ""
                assert override_bucket in ov_stderr and "bucket" in ov_stderr.lower(), (
                    f"Compose-override bucket refusal should report {override_bucket!r}, got:\n{ov_stderr[-800:]}"
                )
                log("5d2 OK (extra compose file overriding backend bucket refused before writing data).")

                # 5d3. Extra compose file adding `storage.env` to `backend`'s `env_file` with a
                #      mismatched key prefix MUST remain in effect when restoring from `env.enc`
                #      and cause restore.sh to refuse BEFORE writing any data, rolling `.env`
                #      back to its exact pre-restore state (both when `.env` was absent and when
                #      replacing an existing `.env` via `--replace-env`).
                storage_override_prefix = "tenant-b-ci-storage-env"
                storage_override_env = (restore_dir / "storage.env").resolve()
                storage_override_compose = tmp_root / "docker-compose.override-backend-storage-env.yml"
                storage_override_env.write_text(
                    f"DALTON_CHAT_UPLOAD_STORAGE_KEY_PREFIX={storage_override_prefix}\n",
                    encoding="utf-8",
                )
                storage_override_compose.write_text(
                    "services:\n"
                    "  backend:\n"
                    "    env_file:\n"
                    f"      - {json.dumps(str(storage_override_env))}\n",
                    encoding="utf-8",
                )
                restored_env_file.unlink()
                try:
                    storage_env_proc = _run_cmd(
                        [
                            "bash",
                            str(restore_dir / "scripts" / "standalone" / "restore.sh"),
                            "--backup-dir",
                            str(restore_backup_dir),
                            "--work-dir",
                            str(restore_dir),
                            "--compose-files",
                            f"{restore_compose_files}:{storage_override_compose}",
                            "--env-passphrase-file",
                            str(passphrase_file),
                            "--project-name",
                            restore_project,
                            "--skip-edge-build",
                        ],
                        cwd=restore_dir,
                        env=restore_sh_env,
                        check=False,
                        redact_env=ctx.env,
                        timeout=120,
                    )
                    assert storage_env_proc.returncode != 0, (
                        "restore.sh MUST refuse when an extra compose file adds storage.env with mismatched key prefix!"
                    )
                    se_stderr = storage_env_proc.stderr or ""
                    assert storage_override_prefix in se_stderr and "key_prefix" in se_stderr.lower(), (
                        f"Extra storage.env key_prefix refusal should report {storage_override_prefix!r}, got:\n{se_stderr[-800:]}"
                    )
                    assert "已把 .env 恢复为恢复前的内容" in se_stderr, (
                        f"Refused restore from env.enc should report rolling back .env, got:\n{se_stderr[-800:]}"
                    )
                    assert not restored_env_file.exists(), (
                        "restore.sh must roll back (remove) newly placed .env when storage.env mismatches backup!"
                    )

                    # Also verify existing .env + --replace-env is restored byte-for-byte on refusal
                    pre_replace_env_text = saved_env_text.rstrip("\n") + "\n# b6-5d3-pre-restore-sentinel\n"
                    restored_env_file.write_text(pre_replace_env_text, encoding="utf-8")
                    os.chmod(restored_env_file, 0o600)
                    storage_env_replace_proc = _run_cmd(
                        [
                            "bash",
                            str(restore_dir / "scripts" / "standalone" / "restore.sh"),
                            "--backup-dir",
                            str(restore_backup_dir),
                            "--work-dir",
                            str(restore_dir),
                            "--compose-files",
                            f"{restore_compose_files}:{storage_override_compose}",
                            "--env-passphrase-file",
                            str(passphrase_file),
                            "--replace-env",
                            "--project-name",
                            restore_project,
                            "--skip-edge-build",
                        ],
                        cwd=restore_dir,
                        env=restore_sh_env,
                        check=False,
                        redact_env=ctx.env,
                        timeout=120,
                    )
                    assert storage_env_replace_proc.returncode != 0, (
                        "restore.sh --replace-env MUST refuse when storage.env has mismatched key prefix!"
                    )
                    ser_stderr = storage_env_replace_proc.stderr or ""
                    assert storage_override_prefix in ser_stderr and "key_prefix" in ser_stderr.lower(), (
                        f"Extra storage.env --replace-env refusal should report {storage_override_prefix!r}, got:\n{ser_stderr[-800:]}"
                    )
                    assert "已把 .env 恢复为恢复前的内容" in ser_stderr, (
                        f"Refused --replace-env should report restoring original .env, got:\n{ser_stderr[-800:]}"
                    )
                    assert restored_env_file.is_file() and restored_env_file.read_text(encoding="utf-8") == pre_replace_env_text, (
                        "restore.sh must restore .env to its exact pre-restore content when refused before writing data!"
                    )
                    assert not list(restore_dir.glob(".env.pre-restore-*")), (
                        "Rolled-back pre-restore backup file should have been moved back into .env!"
                    )
                finally:
                    storage_override_env.unlink(missing_ok=True)
                    for stale_pre in restore_dir.glob(".env.pre-restore-*"):
                        stale_pre.unlink(missing_ok=True)
                    restored_env_file.write_text(saved_env_text, encoding="utf-8")
                    os.chmod(restored_env_file, 0o600)
                log("5d3 OK (extra compose file storage.env key_prefix mismatch refused before writing data and rolled .env back).")

                # 5e. Whole-instance PostgreSQL empty guard: when target DB_NAME is empty,
                #     another non-empty database in the same PostgreSQL instance MUST still
                #     cause restore.sh to refuse and leave that database untouched.
                _run_cmd(
                    [*restore_compose_cmd, "--env-file", str(restored_env_file), "up", "-d", "postgres"],
                    cwd=restore_dir,
                    env=restore_env,
                    redact_env=ctx.env,
                    timeout=120,
                )
                pg_ready_other = False
                for _ in range(45):
                    r_ready = subprocess.run(
                        [
                            *restore_compose_cmd,
                            "--env-file",
                            str(restored_env_file),
                            "exec",
                            "-T",
                            "postgres",
                            "pg_isready",
                            "-h",
                            "127.0.0.1",
                            "-p",
                            "5432",
                            "-U",
                            ctx.db_user,
                            "-d",
                            "template1",
                            "-q",
                        ],
                        cwd=str(restore_dir),
                        env=restore_env,
                        capture_output=True,
                        check=False,
                        timeout=15,
                    )
                    if r_ready.returncode == 0:
                        pg_ready_other = True
                        break
                    time.sleep(2)
                assert pg_ready_other, "Postgres in isolated restore stack did not become ready for other-DB guard check"

                other_db = "other_app_db"
                _run_cmd(
                    [
                        *restore_compose_cmd,
                        "--env-file",
                        str(restored_env_file),
                        "exec",
                        "-T",
                        "postgres",
                        "psql",
                        "-U",
                        ctx.db_user,
                        "-d",
                        "template1",
                        "-v",
                        "ON_ERROR_STOP=1",
                        "-c",
                        f'CREATE DATABASE "{other_db}";',
                    ],
                    cwd=restore_dir,
                    env=restore_env,
                    redact_env=ctx.env,
                    timeout=30,
                )
                _run_cmd(
                    [
                        *restore_compose_cmd,
                        "--env-file",
                        str(restored_env_file),
                        "exec",
                        "-T",
                        "postgres",
                        "psql",
                        "-U",
                        ctx.db_user,
                        "-d",
                        other_db,
                        "-v",
                        "ON_ERROR_STOP=1",
                        "-c",
                        "CREATE TABLE keep_me(id int); INSERT INTO keep_me VALUES (42);",
                    ],
                    cwd=restore_dir,
                    env=restore_env,
                    redact_env=ctx.env,
                    timeout=30,
                )

                other_db_proc = _run_cmd(
                    [
                        "bash",
                        str(restore_dir / "scripts" / "standalone" / "restore.sh"),
                        "--backup-dir",
                        str(restore_backup_dir),
                        "--work-dir",
                        str(restore_dir),
                        "--compose-files",
                        restore_compose_files,
                        "--project-name",
                        restore_project,
                        "--env-passphrase-file",
                        str(passphrase_file),
                        "--replace-env",
                        "--skip-edge-build",
                    ],
                    cwd=restore_dir,
                    env=restore_sh_env,
                    check=False,
                    redact_env=ctx.env,
                    timeout=120,
                )
                assert other_db_proc.returncode != 0, (
                    "restore.sh MUST refuse when another database in the same PostgreSQL instance has data!"
                )
                odb_stderr = other_db_proc.stderr or ""
                assert other_db in odb_stderr, (
                    f"Other-DB refusal stderr should name {other_db!r}, got:\n{odb_stderr[-800:]}"
                )
                assert ctx.db_name in odb_stderr and "backup.sh" in odb_stderr, (
                    f"Other-DB refusal stderr should state backup.sh only backs up {ctx.db_name!r}, got:\n{odb_stderr[-800:]}"
                )
                assert "STANDALONE-DEPLOY.md" in odb_stderr, (
                    f"Other-DB refusal stderr should reference STANDALONE-DEPLOY.md, got:\n{odb_stderr[-800:]}"
                )
                assert "down -v" not in odb_stderr, (
                    f"Other-DB refusal stderr MUST NOT suggest 'down -v' when other databases contain data, got:\n{odb_stderr[-800:]}"
                )
                kept_val = subprocess.check_output(
                    [
                        *restore_compose_cmd,
                        "--env-file",
                        str(restored_env_file),
                        "exec",
                        "-T",
                        "postgres",
                        "psql",
                        "-U",
                        ctx.db_user,
                        "-d",
                        other_db,
                        "-Atqc",
                        "SELECT id FROM keep_me;",
                    ],
                    cwd=str(restore_dir),
                    env=restore_env,
                    text=True,
                    timeout=30,
                ).strip()
                assert kept_val == "42", f"Refused restore modified {other_db}: got {kept_val!r}"

                _run_cmd(
                    [*restore_compose_cmd, "--env-file", str(restored_env_file), "down", "-v"],
                    cwd=restore_dir,
                    env=restore_env,
                    redact_env=ctx.env,
                    timeout=120,
                )
                log("5e OK (another non-empty database in the same PostgreSQL instance refused restore and stayed intact).")

                # 5f. Re-run restore.sh (with --replace-env) cleanly into the empty instance.
                _run_cmd(
                    [
                        "bash",
                        str(restore_dir / "scripts" / "standalone" / "restore.sh"),
                        "--backup-dir",
                        str(restore_backup_dir),
                        "--work-dir",
                        str(restore_dir),
                        "--compose-files",
                        restore_compose_files,
                        "--project-name",
                        restore_project,
                        "--env-passphrase-file",
                        str(passphrase_file),
                        "--replace-env",
                        "--skip-edge-build",
                    ],
                    cwd=restore_dir,
                    env=restore_sh_env,
                    redact_env=ctx.env,
                    timeout=360,
                )

                restored_ca_pem_2 = _wait_for_caddy_internal_ca(
                    restore_compose_cmd, restore_dir, env=restore_env, timeout=60.0
                )
                assert hashlib.sha256(restored_ca_pem_2).hexdigest() == orig_ca_sha, (
                    "Caddy CA root.crt SHA-256 mismatch after manual down -v + restore!"
                )
                _wait_for_https_ready(
                    "localhost", restore_https_port, "/api/v1/auth/cli", context=ssl_ctx, timeout=90.0
                )
                assert _backend_active_bucket(restore_compose_cmd, restore_dir, env=restore_env) == sentinel["bucket"]
                _verify_restored_data(
                    restore_compose_cmd,
                    restore_dir,
                    restore_env,
                    restore_https_port,
                    ssl_ctx,
                    ctx.db_user,
                    ctx.db_name,
                    orig_counts,
                    orig_thread_row,
                    orig_minio_count,
                    sentinel,
                    auth_headers=restore_auth_headers,
                )
                log("5f OK (manual down -v followed by restore.sh succeeded with identical data).")
            finally:
                restored_ca_path.unlink(missing_ok=True)
        finally:
            subprocess.run(
                [*restore_compose_cmd, "down", "-v", "--remove-orphans"],
                cwd=str(restore_dir),
                env=restore_env,
                capture_output=True,
                check=False,
                timeout=120,
            )

    log(
        "5/6 OK (empty-instance restore verified: data consistency, non-empty refusal with live service, "
        "and manual down -v + re-restore)."
    )


def check_upgrade_same_version(
    ctx: _lib.ComposeContext,
    sentinel: dict[str, str],
    ca_pem: bytes,
    https_port: int,
) -> None:
    log("6/6 Verifying scripts/standalone/upgrade.sh (old-backup-first, pre-upgrade tags & snapshot, rolling upgrade)...")
    tls_context = _tls_ctx(ctx)
    compose_files_str = ":".join(str(p) for p in tls_context.compose_files)
    project_name = os.environ["COMPOSE_PROJECT_NAME"]
    assert project_name, "COMPOSE_PROJECT_NAME must be set by run_checks.sh"

    env_release_tar = os.environ.get("STANDALONE_RELEASE_TAR", "").strip()
    assert env_release_tar, (
        "STANDALONE_RELEASE_TAR must be set to a packaged release tarball "
        "(refusing to synthesize a fallback archive or skip image build)"
    )
    release_tar = Path(env_release_tar)
    assert release_tar.is_file(), (
        f"STANDALONE_RELEASE_TAR does not exist: {release_tar}"
    )
    log(f"  Using packaged release tarball from STANDALONE_RELEASE_TAR: {release_tar}")

    pre_backend_cid = _container_id(tls_context, "backend")
    pre_edge_cid = _container_id(tls_context, "edge")

    snapshot_root = ctx.work_dir / ".upgrade-backup"
    existing_snaps = set(snapshot_root.iterdir()) if snapshot_root.is_dir() else set()
    env_file = ctx.work_dir / ".env"
    pre_upgrade_env_bytes = env_file.read_bytes()
    upgrade_owner_secret = (
        _lib.oss_owner_headers(ctx).get(_lib.OWNER_HEADER_NAME)
        or secrets.token_hex(32)
    )
    upgrade_auth_headers = _lib.oss_owner_headers(owner_secret=upgrade_owner_secret)
    upgrade_redact_env = {**ctx.env, _lib.OWNER_SECRET_ENV_KEY: upgrade_owner_secret}

    try:
        # upgrade.sh isolates .env via `env -u` before every compose call. Explicitly set
        # oss auth + owner secret in .env (keeping VITE_DALTON_AUTH intact) so the upgraded
        # oss-group stack stays in oss mode and accepts X-LangAlpha-Owner.
        env_file.write_text(
            _rewrite_env_keys(
                pre_upgrade_env_bytes.decode("utf-8"),
                {
                    "DALTON_AUTH_MODE": "oss",
                    "DALTON_ALLOW_DEV_OSS_AUTH": "1",
                    "HOST_MODE": "oss",
                    _lib.OWNER_SECRET_ENV_KEY: upgrade_owner_secret,
                },
            ),
            encoding="utf-8",
        )
        os.chmod(env_file, 0o600)

        with tempfile.TemporaryDirectory(prefix="b6-upgrade-") as tmpdir:
            tmp_path = Path(tmpdir)
            upgrade_backups = tmp_path / "upgrade-backups"

            upgrade_cmd = [
                "bash",
                str(ctx.work_dir / "scripts" / "standalone" / "upgrade.sh"),
                "--release-tar",
                str(release_tar),
                "--work-dir",
                str(ctx.work_dir),
                "--backup-dir",
                str(upgrade_backups),
                "--compose-files",
                compose_files_str,
                "--project-name",
                project_name,
                "--build-arg",
                "INSTALL_BROWSER_CRAWLER=false",
            ]

            _run_cmd(
                upgrade_cmd,
                cwd=ctx.work_dir,
                redact_env=upgrade_redact_env,
                timeout=600,
            )

            # Confirm pre-upgrade backup was created with the explicit project name
            pre_backups = sorted(p for p in upgrade_backups.glob("dalton-backup-*") if p.is_dir())
            assert len(pre_backups) == 1, f"Expected 1 pre-upgrade backup, got {pre_backups}"
            assert (pre_backups[0] / "postgres.dump").is_file()
            assert (pre_backups[0] / "manifest.json").is_file()
            pre_manifest = json.loads((pre_backups[0] / "manifest.json").read_text(encoding="utf-8"))
            assert pre_manifest.get("compose_project") == project_name, (
                f"Expected pre-upgrade backup compose_project={project_name!r}, "
                f"got {pre_manifest.get('compose_project')!r}"
            )

        # Confirm release snapshot directory & pre-upgrade-* image tags were created
        new_snaps = (set(snapshot_root.iterdir()) if snapshot_root.is_dir() else set()) - existing_snaps
        assert new_snaps, "Expected upgrade.sh to snapshot old release files under .upgrade-backup/<ts>/"

        tags_out = subprocess.check_output(
            ["docker", "images", "--format", "{{.Repository}}:{{.Tag}}"],
            text=True,
            timeout=30,
        )
        assert ":pre-upgrade-" in tags_out, "Expected pre-upgrade-<ts> image tags to be created"

        post_backend_cid = _container_id(tls_context, "backend")
        post_edge_cid = _container_id(tls_context, "edge")
        assert post_backend_cid != pre_backend_cid, (
            f"Expected backend container to be replaced during upgrade (still {post_backend_cid})"
        )
        assert post_edge_cid != pre_edge_cid, (
            f"Expected edge container to be replaced during upgrade (still {post_edge_cid})"
        )

        with tempfile.NamedTemporaryFile(prefix="b6-upg-ca-", suffix=".crt", delete=False) as fp:
            fp.write(ca_pem)
            ca_path = Path(fp.name)
        try:
            ssl_ctx = ssl.create_default_context(cafile=str(ca_path))
            ssl_ctx.check_hostname = True
            ssl_ctx.verify_mode = ssl.CERT_REQUIRED

            _wait_for_https_ready("localhost", https_port, "/__probe/health", context=ssl_ctx, timeout=90.0)
            me_resp = _https_request(
                "GET",
                "localhost",
                https_port,
                "/api/v1/users/me",
                context=ssl_ctx,
                headers=upgrade_auth_headers,
            )
            assert me_resp.status == 200 and me_resp.json()["user"]["user_id"] == LOCAL_DEV_USER, (
                f"Post-upgrade /users/me check failed: {me_resp.status} {me_resp.text}"
            )
            replay_resp = _https_request(
                "GET",
                "localhost",
                https_port,
                f"/api/v1/threads/{sentinel['thread_id']}/messages/replay",
                context=ssl_ctx,
                headers=upgrade_auth_headers,
            )
            assert replay_resp.status == 200, (
                f"Post-upgrade known thread replay failed: {replay_resp.status}"
            )
            post_events = _parse_sse_bytes(replay_resp.body)
            assert _lib.extract_assistant_text(post_events).strip() == sentinel["replay_text"], (
                "Post-upgrade replay text mismatch!"
            )
        finally:
            ca_path.unlink(missing_ok=True)
    finally:
        env_file.write_bytes(pre_upgrade_env_bytes)
        os.chmod(env_file, 0o600)
        # Clean up CI-created .upgrade-backup snapshots
        if snapshot_root.is_dir():
            for snap in list(snapshot_root.iterdir()):
                if snap not in existing_snaps:
                    shutil.rmtree(snap, ignore_errors=True)
            try:
                if not any(snapshot_root.iterdir()):
                    snapshot_root.rmdir()
            except OSError:
                pass

    log("6/6 OK (same-version upgrade backed up first, tagged & snapshotted, replaced services, and preserved replay).")


# =============================================================================
# Batch 3 Step 4: Independent real-stack storage regression scenarios
# (dual-bucket backup/restore, legacy inline -> main-bucket upgrade, and
# external unversioned S3 main bucket + built-in auxiliary bucket backup/restore).
# Each scenario uses a unique `STORAGE_SCENARIO_PREFIX`-prefixed project/container/
# volume/network name and cleans up only resources it created.
# =============================================================================

STORAGE_SCENARIO_PREFIX = "dalton-b6s4-"
STORAGE_SCENARIO_NAMES: tuple[str, ...] = (
    "dual-bucket",
    "inline-upgrade",
    "external-main",
)
STORAGE_DB_COUNT_TABLES: tuple[str, ...] = (
    "users",
    "workspaces",
    "workspace_files",
    "workspace_file_blobs",
    "dalton_chat_file_uploads",
    "alembic_version",
    "alembic_version_dalton",
)
_CLEAN_SHELL_ENV_EXACT: frozenset[str] = frozenset(
    {
        "APP_ENV",
        "DOMAIN",
        "HOST_MODE",
        "PUBLIC_APP_URL",
        "SERVER_BASE_URL",
        "SERVER_SANDBOX_URL",
        "AUTH_USER_ID",
        "BYOK_ENCRYPTION_KEY",
        "INTERNAL_SERVICE_TOKEN",
        "JWT_SIGNING_SECRET",
        "BOOTSTRAP_SETUP_TOKEN",
        "EGRESS_RELAY_SECRET",
        "DATABASE_URL",
        "REDIS_URL",
        _lib.OWNER_SECRET_ENV_KEY,
    }
)
_CLEAN_SHELL_ENV_PREFIXES: tuple[str, ...] = (
    "COMPOSE_",
    "DALTON_",
    "STORAGE_",
    "S3_",
    "DB_",
    "POSTGRES_",
    "REDIS_",
    "MINIO_",
    "SANDBOX_",
    "VITE_",
)
_LEGACY_STRIP_STORAGE_KEYS: frozenset[str] = frozenset(
    {
        "STORAGE_PROVIDER",
        "STORAGE_ENDPOINT_URL",
        "STORAGE_BUCKET_NAME",
        "STORAGE_ACCESS_KEY_ID",
        "STORAGE_SECRET_ACCESS_KEY",
        "STORAGE_REGION",
        "STORAGE_ADDRESSING_STYLE",
        "STORAGE_KEY_PREFIX",
        "STORAGE_PUBLIC_URL_BASE",
    }
)


def _find_free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _pick_unused_subnet() -> str:
    used_subnets: set[str] = set()
    proc = subprocess.run(
        ["docker", "network", "ls", "-q"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if proc.returncode == 0:
        net_ids = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        if net_ids:
            insp = subprocess.run(
                ["docker", "network", "inspect", *net_ids],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            if insp.returncode == 0:
                try:
                    for net in json.loads(insp.stdout):
                        for cfg in ((net.get("IPAM") or {}).get("Config") or []):
                            sub = str(cfg.get("Subnet") or "").strip()
                            if sub:
                                used_subnets.add(sub)
                except json.JSONDecodeError:
                    pass
    for octet in range(220, 249):
        cand = f"172.31.{octet}.0/24"
        if cand not in used_subnets:
            return cand
    raise RuntimeError(f"No unused 172.31.220-248.0/24 subnet available (used={sorted(used_subnets)})")


def _clean_compose_shell_env() -> dict[str, str]:
    cleaned: dict[str, str] = {}
    for k, v in os.environ.items():
        if k in _CLEAN_SHELL_ENV_EXACT or any(k.startswith(p) for p in _CLEAN_SHELL_ENV_PREFIXES):
            continue
        cleaned[k] = v
    return cleaned


def _remove_env_keys(raw_env: str, keys: frozenset[str] | set[str]) -> str:
    out: list[str] = []
    for line in raw_env.splitlines(keepends=True):
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            key_part = stripped.removeprefix("export ").strip()
            for sep in ("=", ":"):
                if sep in key_part:
                    k = key_part.split(sep, 1)[0].strip()
                    if k in keys:
                        break
            else:
                out.append(line)
            continue
        out.append(line)
    return "".join(out)


def _resolve_minio_image(repo_root: Path) -> str:
    from_env = (os.environ.get("DALTON_MINIO_IMAGE") or "").strip()
    if from_env:
        return from_env
    compose_text = (repo_root / "docker-compose.core.yml").read_text(encoding="utf-8")
    match = re.search(r"\$\{DALTON_MINIO_IMAGE:-([^}]+)\}", compose_text)
    if match:
        return match.group(1).strip()
    return "cgr.dev/chainguard/minio@sha256:e70b2b1e74d79457f808710483bd726ff364529ca30736eaa15a6ab547d3a5a7"


def _stage_full_release_tree(src_repo: Path, dst_dir: Path) -> None:
    """Copy a clean standalone release working tree for real `upgrade.sh` builds."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    excludes = (
        ".git",
        ".venv",
        ".agy",
        ".env",
        "backups",
        "ci-artifacts",
        ".upgrade-backup",
        ".restore-backup",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "node_modules",
        "web/node_modules",
        "web/dist",
        "web/.vite",
    )
    if shutil.which("rsync"):
        cmd = ["rsync", "-a"]
        for ex in excludes:
            cmd.extend(["--exclude", ex])
        cmd.extend([f"{src_repo}/", f"{dst_dir}/"])
        _run_cmd(cmd, cwd=src_repo, timeout=180)
        return

    tar_cmd = ["tar", "-cf", "-"]
    for ex in excludes:
        tar_cmd.extend(["--exclude", f"./{ex}", "--exclude", ex])
    tar_cmd.append(".")
    p1 = subprocess.Popen(tar_cmd, cwd=str(src_repo), stdout=subprocess.PIPE)
    assert p1.stdout is not None
    p2 = subprocess.Popen(["tar", "-xf", "-", "-C", str(dst_dir)], stdin=p1.stdout)
    p1.stdout.close()
    rc2 = p2.wait(timeout=180)
    rc1 = p1.wait(timeout=180)
    if rc1 != 0 or rc2 != 0:
        raise RuntimeError(f"Failed staging release tree via tar (rc1={rc1}, rc2={rc2})")


def _make_legacy_inline_compose_core(compose_core_path: Path) -> None:
    """Rewrite a staged `docker-compose.core.yml` to simulate a pre-Batch-3 full-inline stack."""
    text = compose_core_path.read_text(encoding="utf-8")
    removed_mem = text.count("${DALTON_MINIO_MEM_LIMIT:-1g}")
    assert removed_mem == 2, f"Expected 2 MinIO 1g mem_limit lines, found {removed_mem}"
    text = text.replace("${DALTON_MINIO_MEM_LIMIT:-1g}", "${DALTON_MINIO_MEM_LIMIT:-512m}")

    storage_env_block = (
        "      STORAGE_PROVIDER: ${STORAGE_PROVIDER:-s3}\n"
        "      STORAGE_ENDPOINT_URL: ${STORAGE_ENDPOINT_URL:-http://minio:9000}\n"
        "      STORAGE_BUCKET_NAME: ${STORAGE_BUCKET_NAME-dalton-storage}\n"
        "      STORAGE_REGION: ${STORAGE_REGION:-us-east-1}\n"
        "      STORAGE_ADDRESSING_STYLE: ${STORAGE_ADDRESSING_STYLE:-path}\n"
    )
    storage_blocks = text.count(storage_env_block)
    assert storage_blocks == 2, (
        f"Expected 2 STORAGE_* env blocks (minio-init + backend), found {storage_blocks}"
    )
    text = text.replace(storage_env_block, "")

    fallback_pattern = re.compile(
        r'        _storage_ep=.*?\n'
        r'        if \[ "\$\$\{_storage_ep\}" = "http://minio:9000" \]; then\n'
        r'          export STORAGE_ACCESS_KEY_ID=.*?\n'
        r'          export STORAGE_SECRET_ACCESS_KEY=.*?\n'
        r'          export STORAGE_PUBLIC_URL_BASE=.*?\n'
        r'        fi\n',
        re.DOTALL,
    )
    text, n_fallback = fallback_pattern.subn("", text)
    assert n_fallback == 1, (
        f"Expected 1 built-in MinIO backend fallback block, found {n_fallback}"
    )
    compose_core_path.write_text(text, encoding="utf-8")


def _docker_image_exists(image_ref: str) -> bool:
    proc = subprocess.run(
        ["docker", "image", "inspect", image_ref],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    return proc.returncode == 0


def _ensure_base_images(
    repo_root: Path,
    *,
    force_build: bool = False,
) -> None:
    required = ("dalton-core-backend:local", "dalton-core-edge:local", "dalton-postgres:18-pgvector")
    missing = [img for img in required if not _docker_image_exists(img)]
    if not force_build and not missing:
        return
    log(
        f"Building standalone core base images ({'forced' if force_build else f'missing={missing}'})..."
    )
    with tempfile.TemporaryDirectory(prefix="b6s4-build-") as build_tmp:
        build_env = Path(build_tmp) / ".env"
        build_env.write_text(
            "APP_ENV=core\nDALTON_PROFILE=core\nDALTON_AUTH_MODE=oss\n"
            "DALTON_ALLOW_DEV_OSS_AUTH=1\nHOST_MODE=oss\nVITE_DALTON_AUTH=\n"
            "DB_PASSWORD=build-placeholder\nREDIS_PASSWORD=build-placeholder\n"
            "MINIO_ROOT_USER=build-placeholder\nMINIO_ROOT_PASSWORD=build-placeholder\n",
            encoding="utf-8",
        )
        os.chmod(build_env, 0o600)
        _run_cmd(
            [
                "docker",
                "compose",
                "-p",
                f"{STORAGE_SCENARIO_PREFIX}imgbuild",
                "--project-directory",
                str(repo_root),
                "-f",
                str(repo_root / "docker-compose.yml"),
                "-f",
                str(repo_root / "docker-compose.core.yml"),
                "--env-file",
                str(build_env),
                "build",
                "--build-arg",
                "INSTALL_BROWSER_CRAWLER=false",
                "postgres",
                "backend",
                "edge",
            ],
            cwd=repo_root,
            env=_clean_compose_shell_env(),
            timeout=900,
        )


def _build_compose_cmd(
    project_name: str,
    work_dir: Path,
    compose_files: list[Path],
    env_file: Path,
) -> list[str]:
    cmd = [
        "docker",
        "compose",
        "-p",
        project_name,
        "--project-directory",
        str(work_dir),
    ]
    for cf in compose_files:
        cmd.extend(["-f", str(cf)])
    cmd.extend(["--env-file", str(env_file)])
    return cmd


def _wait_for_backend_health(
    compose_cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    *,
    timeout: float = 120.0,
) -> None:
    deadline = time.monotonic() + timeout
    last_err = "no response"
    while time.monotonic() < deadline:
        proc = subprocess.run(
            [*compose_cmd, "exec", "-T", "backend", "curl", "-sf", "http://127.0.0.1:8000/health"],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        if proc.returncode == 0:
            return
        last_err = (proc.stderr or proc.stdout or "")[-300:]
        time.sleep(2.0)
    raise TimeoutError(f"backend /health not ready within {timeout}s (last: {last_err})")


def _wait_for_minio_container_ready(container_name: str, *, timeout: float = 60.0) -> None:
    deadline = time.monotonic() + timeout
    last_err = "no response"
    probe = (
        "exec 3<>/dev/tcp/127.0.0.1/9000 && "
        "printf 'GET /minio/health/live HTTP/1.0\\r\\nHost: localhost\\r\\n\\r\\n' >&3 && "
        "read -r line <&3 && [[ \"$line\" == *\" 200 \"* ]]"
    )
    while time.monotonic() < deadline:
        proc = subprocess.run(
            ["docker", "exec", container_name, "bash", "-c", probe],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        if proc.returncode == 0:
            return
        last_err = (proc.stderr or proc.stdout or "")[-300:]
        time.sleep(1.0)
    raise TimeoutError(f"MinIO container {container_name} not ready within {timeout}s (last: {last_err})")


def _in_backend_python(
    compose_cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    code: str,
    *,
    extra_env: dict[str, str] | None = None,
    timeout: float = 90.0,
) -> str:
    exec_args = ["exec", "-T"]
    for k, v in (extra_env or {}).items():
        exec_args.extend(["-e", f"{k}={v}"])
    exec_args.extend(["backend", "uv", "run", "--no-sync", "python", "-c", code])
    proc = _run_cmd(
        [*compose_cmd, *exec_args],
        cwd=cwd,
        env=env,
        timeout=timeout,
    )
    return proc.stdout.strip()


def _psql_query_cmd(
    compose_cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    db_user: str,
    db_name: str,
    sql: str,
) -> str:
    proc = _run_cmd(
        [
            *compose_cmd,
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            db_user,
            "-d",
            db_name,
            "-v",
            "ON_ERROR_STOP=1",
            "-Atqc",
            sql,
        ],
        cwd=cwd,
        env=env,
        timeout=30,
    )
    return proc.stdout.strip()


def _snapshot_storage_db_counts(
    compose_cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    db_user: str,
    db_name: str,
) -> dict[str, int]:
    return {
        table: int(
            _psql_query_cmd(compose_cmd, cwd, env, db_user, db_name, f"SELECT COUNT(*) FROM {table};")
        )
        for table in STORAGE_DB_COUNT_TABLES
    }


def _seed_scenario_user_and_workspace(
    edge_url: str,
    owner_headers: dict[str, str],
    compose_cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    db_user: str,
    db_name: str,
    ws_name: str,
) -> str:
    _psql_query_cmd(
        compose_cmd,
        cwd,
        env,
        db_user,
        db_name,
        (
            f"INSERT INTO users (user_id, email, name) "
            f"VALUES ('{LOCAL_DEV_USER}', 'local-dev@localhost.test', 'Local Dev User') "
            f"ON CONFLICT (user_id) DO NOTHING;"
        ),
    )
    ws_resp = _lib.http_request(
        "POST",
        f"{edge_url}/api/v1/workspaces",
        headers=owner_headers,
        json_body={"name": ws_name},
    )
    assert ws_resp.status == 201, f"Create workspace failed: {ws_resp.status} {ws_resp.text}"
    return str(ws_resp.json()["workspace_id"])


def _upload_scenario_chat_attachment(
    edge_url: str,
    owner_headers: dict[str, str],
    compose_cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    db_user: str,
    db_name: str,
    workspace_id: str,
    filename: str,
    payload: bytes,
) -> dict[str, str]:
    sha = hashlib.sha256(payload).hexdigest()
    init_resp = _lib.http_request(
        "POST",
        f"{edge_url}/api/v1/dalton/chat-uploads",
        headers=owner_headers,
        json_body={
            "workspace_id": workspace_id,
            "filename": filename,
            "size_bytes": len(payload),
            "mime_type": "text/plain",
            "sha256": sha,
        },
    )
    assert init_resp.status == 200, f"Initiate chat upload failed: {init_resp.status} {init_resp.text}"
    upload_id = str(init_resp.json()["upload_id"])

    part_headers = dict(owner_headers)
    part_headers["Content-Type"] = "text/plain"
    part_headers["X-Part-Sha256"] = sha
    part_resp = _lib.http_request(
        "PUT",
        f"{edge_url}/api/v1/dalton/chat-uploads/{upload_id}/parts/1",
        headers=part_headers,
        data=payload,
    )
    assert part_resp.status == 200, f"Upload chat part failed: {part_resp.status} {part_resp.text}"

    comp_resp = _lib.http_request(
        "POST",
        f"{edge_url}/api/v1/dalton/chat-uploads/{upload_id}/complete",
        headers=owner_headers,
        json_body={"sha256": sha},
    )
    assert comp_resp.status == 200, f"Complete chat upload failed: {comp_resp.status} {comp_resp.text}"

    object_key = _psql_query_cmd(
        compose_cmd,
        cwd,
        env,
        db_user,
        db_name,
        f"SELECT object_key FROM dalton_chat_file_uploads WHERE upload_id = '{upload_id}';",
    )
    assert object_key, f"Missing object_key for upload {upload_id}"
    return {"upload_id": upload_id, "object_key": object_key, "sha256": sha}


def _write_workspace_file_in_backend(
    compose_cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    *,
    workspace_id: str,
    user_id: str,
    file_path: str,
    content_text: str,
    mode: str,
) -> dict[str, Any]:
    """Write a workspace file in `blob` or `inline` mode via production persistence functions."""
    code = """
import asyncio, hashlib, json, os
from src.dalton.storage_config import resolve as resolve_storage
from src.server.database.blob_keys import blob_key
from src.server.database.pool import get_or_create_pool
from src.server.database.workspace_file import bulk_upsert_files, get_file
from src.server.database.workspace_file_blobs import store_blob
from src.server.services.persistence.resolve import resolve_file_bytes
from src.utils.storage import is_storage_enabled

ws_id = os.environ["B6_WS_ID"]
uid = os.environ["B6_USER_ID"]
fpath = os.environ["B6_FILE_PATH"]
text = os.environ["B6_CONTENT_TEXT"]
mode = os.environ["B6_WRITE_MODE"]
data = text.encode("utf-8")
sha = hashlib.sha256(data).hexdigest()

async def _run():
    pool = get_or_create_pool()
    await pool.open()
    try:
        enabled = is_storage_enabled()
        cfg = resolve_storage()
        if mode == "blob":
            assert enabled, f"Expected main storage enabled for blob write, cfg={cfg}"
            await store_blob(uid, sha, data)
            row = {
                "file_path": fpath,
                "file_name": fpath.rsplit("/", 1)[-1],
                "file_size": len(data),
                "content_hash": sha,
                "content_text": None,
                "content_binary": None,
                "blob_sha256": sha,
                "pack_sha256": None,
                "pack_offset": None,
                "mime_type": "text/plain",
                "is_binary": False,
                "permissions": "0644",
                "sandbox_modified_at": None,
                "kind": "file",
                "symlink_target": None,
            }
        elif mode == "inline":
            assert not enabled, f"Expected main storage disabled for inline write, cfg={cfg}"
            row = {
                "file_path": fpath,
                "file_name": fpath.rsplit("/", 1)[-1],
                "file_size": len(data),
                "content_hash": sha,
                "content_text": text,
                "content_binary": None,
                "blob_sha256": None,
                "pack_sha256": None,
                "pack_offset": None,
                "mime_type": "text/plain",
                "is_binary": False,
                "permissions": "0644",
                "sandbox_modified_at": None,
                "kind": "file",
                "symlink_target": None,
            }
        else:
            raise ValueError(f"Unknown mode: {mode}")
        written = await bulk_upsert_files(ws_id, [row])
        assert written == 1, f"Expected 1 row written, got {written}"
        rec = await get_file(ws_id, fpath, include_content=True)
        assert rec is not None, f"Row not found after write: {fpath}"
        got = await resolve_file_bytes(rec, user_id=uid)
        assert got == data, "Readback bytes mismatch immediately after write"
        print(json.dumps({
            "sha256": sha,
            "size": len(data),
            "blob_key": blob_key(uid, sha),
            "is_storage_enabled": enabled,
            "bucket_name": cfg.bucket_name,
            "endpoint_url": cfg.endpoint_url,
            "blob_sha256": rec.get("blob_sha256"),
            "has_inline_text": rec.get("content_text") is not None,
        }))
    finally:
        await pool.close()

asyncio.run(_run())
"""
    out = _in_backend_python(
        compose_cmd,
        cwd,
        env,
        code,
        extra_env={
            "B6_WS_ID": workspace_id,
            "B6_USER_ID": user_id,
            "B6_FILE_PATH": file_path,
            "B6_CONTENT_TEXT": content_text,
            "B6_WRITE_MODE": mode,
        },
    )
    return json.loads(out.splitlines()[-1])


def _read_workspace_file_in_backend(
    compose_cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    *,
    workspace_id: str,
    user_id: str,
    file_path: str,
) -> dict[str, Any]:
    """Read a workspace file via the production read ladder (`get_file` + `resolve_file_bytes`)."""
    code = """
import asyncio, hashlib, json, os
from src.dalton.storage_config import resolve as resolve_storage
from src.server.database.pool import get_or_create_pool
from src.server.database.workspace_file import get_file
from src.server.services.persistence.resolve import resolve_file_bytes
from src.utils.storage import is_storage_enabled

ws_id = os.environ["B6_WS_ID"]
uid = os.environ["B6_USER_ID"]
fpath = os.environ["B6_FILE_PATH"]

async def _run():
    pool = get_or_create_pool()
    await pool.open()
    try:
        rec = await get_file(ws_id, fpath, include_content=True)
        assert rec is not None, f"Workspace file not found: {fpath}"
        raw = await resolve_file_bytes(rec, user_id=uid)
        assert raw is not None, f"resolve_file_bytes returned None for {fpath}"
        cfg = resolve_storage()
        print(json.dumps({
            "sha256": hashlib.sha256(raw).hexdigest(),
            "size": len(raw),
            "text": raw.decode("utf-8", errors="replace"),
            "blob_sha256": rec.get("blob_sha256"),
            "has_inline_text": rec.get("content_text") is not None,
            "is_storage_enabled": is_storage_enabled(),
            "bucket_name": cfg.bucket_name,
            "endpoint_url": cfg.endpoint_url,
        }))
    finally:
        await pool.close()

asyncio.run(_run())
"""
    out = _in_backend_python(
        compose_cmd,
        cwd,
        env,
        code,
        extra_env={
            "B6_WS_ID": workspace_id,
            "B6_USER_ID": user_id,
            "B6_FILE_PATH": file_path,
        },
    )
    return json.loads(out.splitlines()[-1])


def _inspect_s3_bucket_in_backend(
    compose_cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    *,
    bucket: str,
    prefix: str = "",
    endpoint_url: str | None = None,
    access_key: str | None = None,
    secret_key: str | None = None,
) -> dict[str, Any]:
    """Return bucket metadata (versioning, lifecycle IDs, policy, objects with sha256/ct)."""
    code = """
import hashlib, json, os, boto3
from botocore.config import Config
from botocore.exceptions import ClientError

def _e(*ks, d=""):
    for k in ks:
        v = (os.getenv(k) or "").strip()
        if v:
            return v
    return d

ep = (os.getenv("B6_S3_ENDPOINT") or "").strip() or _e("DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL", d="http://minio:9000")
ak = (os.getenv("B6_S3_AK") or "").strip() or _e("MINIO_ROOT_USER", "DALTON_CHAT_UPLOAD_STORAGE_ACCESS_KEY_ID")
sk = (os.getenv("B6_S3_SK") or "").strip() or _e("MINIO_ROOT_PASSWORD", "DALTON_CHAT_UPLOAD_STORAGE_SECRET_ACCESS_KEY")
bucket = os.environ["B6_S3_BUCKET"]
prefix = os.getenv("B6_S3_PREFIX") or ""

c = boto3.client(
    "s3",
    endpoint_url=ep,
    aws_access_key_id=ak,
    aws_secret_access_key=sk,
    region_name="us-east-1",
    config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
)
buckets = sorted(b["Name"] for b in (c.list_buckets().get("Buckets") or []) if b.get("Name"))
result = {"all_buckets": buckets, "exists": bucket in buckets}
if bucket in buckets:
    ver = c.get_bucket_versioning(Bucket=bucket)
    result["versioning"] = ver.get("Status") or ""
    try:
        lc = c.get_bucket_lifecycle_configuration(Bucket=bucket)
        result["lifecycle_ids"] = sorted(
            str(r.get("ID") or "") for r in (lc.get("Rules") or []) if r.get("ID")
        )
    except ClientError:
        result["lifecycle_ids"] = []
    try:
        pol = c.get_bucket_policy(Bucket=bucket)
        result["policy"] = pol.get("Policy") or ""
    except ClientError:
        result["policy"] = ""
    objs = {}
    kwargs = {"Bucket": bucket}
    if prefix:
        kwargs["Prefix"] = prefix
    for page in c.get_paginator("list_objects_v2").paginate(**kwargs):
        for entry in page.get("Contents") or []:
            key = entry["Key"]
            if key == ".dalton-restore.json":
                continue
            resp = c.get_object(Bucket=bucket, Key=key)
            h = hashlib.sha256()
            size = 0
            for ch in resp["Body"].iter_chunks(chunk_size=1024 * 1024):
                if ch:
                    h.update(ch)
                    size += len(ch)
            resp["Body"].close()
            objs[key] = {
                "sha256": h.hexdigest(),
                "size": size,
                "content_type": resp.get("ContentType") or "",
            }
    result["objects"] = objs
print(json.dumps(result))
"""
    extra: dict[str, str] = {"B6_S3_BUCKET": bucket, "B6_S3_PREFIX": prefix}
    if endpoint_url:
        extra["B6_S3_ENDPOINT"] = endpoint_url
    if access_key:
        extra["B6_S3_AK"] = access_key
    if secret_key:
        extra["B6_S3_SK"] = secret_key
    out = _in_backend_python(compose_cmd, cwd, env, code, extra_env=extra)
    return json.loads(out.splitlines()[-1])


def _run_ext_s3_helper(
    network_name: str,
    endpoint_url: str,
    access_key: str,
    secret_key: str,
    code: str,
    *,
    extra_env: dict[str, str] | None = None,
) -> str:
    """Run a one-shot boto3 snippet against the simulated external MinIO container (no leftover container)."""
    cmd = [
        "docker",
        "run",
        "--rm",
        "--network",
        network_name,
        "--entrypoint",
        "/usr/bin/tini",
        "-e",
        f"B6_EXT_EP={endpoint_url}",
        "-e",
        f"B6_EXT_AK={access_key}",
        "-e",
        f"B6_EXT_SK={secret_key}",
    ]
    for k, v in (extra_env or {}).items():
        cmd.extend(["-e", f"{k}={v}"])
    cmd.extend(
        [
            "dalton-core-backend:local",
            "-s",
            "--",
            "uv",
            "run",
            "--no-sync",
            "python",
            "-c",
            code,
        ]
    )
    proc = _run_cmd(cmd, cwd=Path.cwd(), timeout=60)
    return proc.stdout.strip()


def _read_minio_manifest_from_backup(backup_dir: Path) -> dict[str, Any]:
    tar_path = backup_dir / "minio-objects.tar.gz"
    assert tar_path.is_file(), f"Missing {tar_path}"
    with tarfile.open(tar_path, "r:gz") as tf:
        for member in tf.getmembers():
            if member.name.lstrip("./") == "_minio_manifest.json":
                fp = tf.extractfile(member)
                assert fp is not None
                return json.loads(fp.read().decode("utf-8"))
    raise AssertionError(f"_minio_manifest.json not found in {tar_path}")


def _teardown_compose_project(
    compose_cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    project_name: str,
) -> None:
    """Stop and remove ONLY containers, networks, and volumes belonging to `project_name`."""
    assert project_name.startswith(STORAGE_SCENARIO_PREFIX), (
        f"Refusing to tear down project without prefix {STORAGE_SCENARIO_PREFIX!r}: {project_name!r}"
    )
    # The upgrade scenario can replace its work dir; fall back to tearing the
    # project down by name, which needs no compose files.
    cmd = (
        [*compose_cmd, "down", "-v", "--remove-orphans"]
        if cwd.is_dir()
        else ["docker", "compose", "-p", project_name, "down", "-v", "--remove-orphans"]
    )
    subprocess.run(
        cmd,
        cwd=str(cwd) if cwd.is_dir() else str(Path.home()),
        env=env,
        capture_output=True,
        check=False,
        timeout=120,
    )
    vols_proc = subprocess.run(
        [
            "docker",
            "volume",
            "ls",
            "-q",
            "--filter",
            f"label=com.docker.compose.project={project_name}",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    for vol in (v.strip() for v in (vols_proc.stdout or "").splitlines() if v.strip()):
        if vol.startswith(f"{project_name}_"):
            subprocess.run(
                ["docker", "volume", "rm", "-f", vol],
                capture_output=True,
                check=False,
                timeout=30,
            )


def run_scenario_dual_bucket_backup_restore(
    repo_root: Path,
    *,
    force_build: bool = False,
) -> None:
    """Scenario 1: Default dual-bucket install -> backup -> wipe -> restore -> verify DB + both buckets."""
    run_id = f"{os.getpid()}-{secrets.token_hex(3)}"
    project_name = f"{STORAGE_SCENARIO_PREFIX}dual-{run_id}"
    edge_port = _find_free_loopback_port()
    subnet = _pick_unused_subnet()
    owner_secret = secrets.token_hex(32)
    owner_headers = _lib.oss_owner_headers(owner_secret=owner_secret)
    shell_env = _clean_compose_shell_env()

    log(f"[scenario:dual-bucket] Starting (project={project_name}, port={edge_port}, subnet={subnet})...")
    _ensure_base_images(repo_root, force_build=force_build)

    with tempfile.TemporaryDirectory(prefix="b6s4-dual-") as tmpdir:
        tmp_root = Path(tmpdir)
        work_dir = tmp_root / "work"
        backups_root = tmp_root / "backups"
        passphrase_file = tmp_root / "backup.pass"
        passphrase_file.write_text(f"b6s4-dual-pass-{secrets.token_hex(16)}\n", encoding="utf-8")
        os.chmod(passphrase_file, 0o600)

        _prepare_clean_restore_dir(repo_root, work_dir)
        _run_cmd(
            [
                "bash",
                str(work_dir / "scripts" / "standalone" / "init.sh"),
                "--non-interactive",
                "--skip-sandbox-build",
                "--domain",
                "localhost",
            ],
            cwd=work_dir,
            env=shell_env,
            timeout=90,
        )
        env_file = work_dir / ".env"
        init_env = _lib.load_env_file(env_file)
        assert init_env.get("STORAGE_PROVIDER") == "s3", f"Expected default STORAGE_PROVIDER=s3, got {init_env.get('STORAGE_PROVIDER')!r}"
        assert init_env.get("STORAGE_BUCKET_NAME") == "dalton-storage", (
            f"Expected default STORAGE_BUCKET_NAME=dalton-storage, got {init_env.get('STORAGE_BUCKET_NAME')!r}"
        )
        assert init_env.get("DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME") == "chat-uploads", (
            f"Expected default chat bucket chat-uploads, got {init_env.get('DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME')!r}"
        )

        env_file.write_text(
            _rewrite_env_keys(
                env_file.read_text(encoding="utf-8"),
                {
                    "COMPOSE_PROJECT_NAME": project_name,
                    "SANDBOX_DOCKER_NETWORK": f"{project_name}_sandbox",
                    "DALTON_CORE_INTERNAL_SUBNET": subnet,
                    "DALTON_EDGE_PORT": str(edge_port),
                    "PUBLIC_APP_URL": f"http://127.0.0.1:{edge_port}",
                    "SERVER_BASE_URL": f"http://127.0.0.1:{edge_port}",
                    "DALTON_AUTH_MODE": "oss",
                    "DALTON_ALLOW_DEV_OSS_AUTH": "1",
                    "HOST_MODE": "oss",
                    _lib.OWNER_SECRET_ENV_KEY: owner_secret,
                },
            ),
            encoding="utf-8",
        )
        os.chmod(env_file, 0o600)
        cfg_env = _lib.load_env_file(env_file)
        db_user = cfg_env.get("DB_USER") or "postgres"
        db_name = cfg_env.get("DB_NAME") or "postgres"

        compose_files = [
            work_dir / "docker-compose.yml",
            work_dir / "docker-compose.core.yml",
        ]
        compose_files_str = ":".join(str(p) for p in compose_files)
        compose_cmd = _build_compose_cmd(project_name, work_dir, compose_files, env_file)
        edge_url = f"http://127.0.0.1:{edge_port}"

        try:
            _run_cmd([*compose_cmd, "up", "-d"], cwd=work_dir, env=shell_env, timeout=240)
            _wait_for_backend_health(compose_cmd, work_dir, shell_env, timeout=120.0)
            _lib.wait_for_http_ready(f"{edge_url}/api/v1/auth/cli", timeout=60.0)

            # Verify both buckets and managed rules created by minio-init
            main_info = _inspect_s3_bucket_in_backend(compose_cmd, work_dir, shell_env, bucket="dalton-storage")
            aux_info = _inspect_s3_bucket_in_backend(compose_cmd, work_dir, shell_env, bucket="chat-uploads")
            assert main_info["exists"] and main_info["versioning"] == "Enabled", (
                f"Expected versioned dalton-storage, got {main_info}"
            )
            assert "avatars/*" in main_info["policy"], f"Expected avatars/* policy on dalton-storage, got {main_info['policy']!r}"
            assert aux_info["exists"] and aux_info["versioning"] == "Enabled", (
                f"Expected versioned chat-uploads, got {aux_info}"
            )
            assert not aux_info["policy"], f"Expected private chat-uploads policy, got {aux_info['policy']!r}"

            # Seed workspace file in main bucket + chat upload in auxiliary bucket
            ws_id = _seed_scenario_user_and_workspace(
                edge_url, owner_headers, compose_cmd, work_dir, shell_env, db_user, db_name, "b6s4-dual-ws"
            )
            ws_text = "DALTON_B6S4_DUAL_MAIN_BUCKET_PAYLOAD\n" * 64
            ws_meta = _write_workspace_file_in_backend(
                compose_cmd,
                work_dir,
                shell_env,
                workspace_id=ws_id,
                user_id=LOCAL_DEV_USER,
                file_path="reports/dual_bucket_sentinel.txt",
                content_text=ws_text,
                mode="blob",
            )
            assert ws_meta["bucket_name"] == "dalton-storage" and ws_meta["blob_sha256"] == ws_meta["sha256"]

            chat_payload = b"DALTON_B6S4_DUAL_AUX_CHAT_UPLOAD\n" * 64
            chat_meta = _upload_scenario_chat_attachment(
                edge_url,
                owner_headers,
                compose_cmd,
                work_dir,
                shell_env,
                db_user,
                db_name,
                ws_id,
                "dual_aux_sentinel.txt",
                chat_payload,
            )

            orig_counts = _snapshot_storage_db_counts(compose_cmd, work_dir, shell_env, db_user, db_name)
            orig_main = _inspect_s3_bucket_in_backend(compose_cmd, work_dir, shell_env, bucket="dalton-storage")["objects"]
            orig_aux = _inspect_s3_bucket_in_backend(compose_cmd, work_dir, shell_env, bucket="chat-uploads")["objects"]
            assert ws_meta["blob_key"] in orig_main, f"Main blob missing from dalton-storage: {orig_main}"
            assert chat_meta["object_key"] in orig_aux, f"Chat upload missing from chat-uploads: {orig_aux}"

            # Backup
            _run_cmd(
                [
                    "bash",
                    str(work_dir / "scripts" / "standalone" / "backup.sh"),
                    "--work-dir",
                    str(work_dir),
                    "--output-dir",
                    str(backups_root),
                    "--retain",
                    "2",
                    "--env-passphrase-file",
                    str(passphrase_file),
                    "--compose-files",
                    compose_files_str,
                    "--project-name",
                    project_name,
                ],
                cwd=work_dir,
                env=shell_env,
                timeout=300,
            )
            backup_dirs = sorted(p for p in backups_root.glob("dalton-backup-*") if p.is_dir())
            assert len(backup_dirs) == 1, f"Expected 1 backup dir, got {backup_dirs}"
            backup_dir = backup_dirs[0]
            minio_manifest = _read_minio_manifest_from_backup(backup_dir)
            targets = minio_manifest.get("targets") or {}
            assert (targets.get("general") or {}).get("bucket") == "dalton-storage", (
                f"Backup manifest missing general dalton-storage target: {targets}"
            )
            assert (targets.get("chat_upload") or {}).get("bucket") == "chat-uploads", (
                f"Backup manifest missing chat_upload chat-uploads target: {targets}"
            )

            # Wipe containers and volumes for this scenario's project only
            _teardown_compose_project(compose_cmd, work_dir, shell_env, project_name)

            # Restore into the now-empty instance
            _run_cmd(
                [
                    "bash",
                    str(work_dir / "scripts" / "standalone" / "restore.sh"),
                    "--work-dir",
                    str(work_dir),
                    "--backup-dir",
                    str(backup_dir),
                    "--compose-files",
                    compose_files_str,
                    "--project-name",
                    project_name,
                    "--env-passphrase-file",
                    str(passphrase_file),
                    "--replace-env",
                    "--skip-edge-build",
                ],
                cwd=work_dir,
                env=shell_env,
                timeout=360,
            )
            _wait_for_backend_health(compose_cmd, work_dir, shell_env, timeout=120.0)
            _lib.wait_for_http_ready(f"{edge_url}/api/v1/auth/cli", timeout=60.0)

            # Verify DB counts, main bucket objects, auxiliary bucket objects, and read ladder
            restored_counts = _snapshot_storage_db_counts(compose_cmd, work_dir, shell_env, db_user, db_name)
            assert restored_counts == orig_counts, (
                f"DB counts mismatch after dual-bucket restore: {restored_counts} != {orig_counts}"
            )
            restored_main = _inspect_s3_bucket_in_backend(compose_cmd, work_dir, shell_env, bucket="dalton-storage")["objects"]
            restored_aux = _inspect_s3_bucket_in_backend(compose_cmd, work_dir, shell_env, bucket="chat-uploads")["objects"]
            assert restored_main == orig_main, (
                f"Main bucket objects mismatch after restore:\n  orig={orig_main}\n  restored={restored_main}"
            )
            assert restored_aux == orig_aux, (
                f"Auxiliary bucket objects mismatch after restore:\n  orig={orig_aux}\n  restored={restored_aux}"
            )
            readback = _read_workspace_file_in_backend(
                compose_cmd,
                work_dir,
                shell_env,
                workspace_id=ws_id,
                user_id=LOCAL_DEV_USER,
                file_path="reports/dual_bucket_sentinel.txt",
            )
            assert readback["sha256"] == ws_meta["sha256"] and readback["blob_sha256"] == ws_meta["sha256"], (
                f"Restored workspace file readback mismatch: {readback}"
            )
            log(
                f"[scenario:dual-bucket] PASS (main={len(restored_main)} obj, aux={len(restored_aux)} obj, "
                f"db={restored_counts})."
            )
        finally:
            _teardown_compose_project(compose_cmd, work_dir, shell_env, project_name)


def run_scenario_inline_upgrade_to_main_bucket(
    repo_root: Path,
    *,
    release_tar: Path | None = None,
    force_build: bool = False,
) -> None:
    """Scenario 2: Legacy full-inline install upgrades in-place via `upgrade.sh` -> old inline readable, new writes go to main bucket."""
    run_id = f"{os.getpid()}-{secrets.token_hex(3)}"
    project_name = f"{STORAGE_SCENARIO_PREFIX}upg-{run_id}"
    edge_port = _find_free_loopback_port()
    subnet = _pick_unused_subnet()
    owner_secret = secrets.token_hex(32)
    owner_headers = _lib.oss_owner_headers(owner_secret=owner_secret)
    shell_env = _clean_compose_shell_env()

    backend_repo = f"{STORAGE_SCENARIO_PREFIX}upg-backend-{run_id}"
    edge_repo = f"{STORAGE_SCENARIO_PREFIX}upg-edge-{run_id}"
    scenario_backend_img = f"{backend_repo}:local"
    scenario_edge_img = f"{edge_repo}:local"

    log(f"[scenario:inline-upgrade] Starting (project={project_name}, port={edge_port}, subnet={subnet})...")
    _ensure_base_images(repo_root, force_build=force_build)

    existing_crawler_tags = set(
        subprocess.check_output(
            ["docker", "images", "dalton-core-crawler", "--format", "{{.Repository}}:{{.Tag}}"],
            text=True,
            timeout=30,
        ).splitlines()
    )
    _run_cmd(["docker", "tag", "dalton-core-backend:local", scenario_backend_img], cwd=repo_root, timeout=30)
    _run_cmd(["docker", "tag", "dalton-core-edge:local", scenario_edge_img], cwd=repo_root, timeout=30)

    compose_cmd: list[str] = []
    work_dir_ref: Path | None = None
    try:
        with tempfile.TemporaryDirectory(prefix="b6s4-upg-") as tmpdir:
            tmp_root = Path(tmpdir)
            new_release_dir = tmp_root / "new-release"
            work_dir = tmp_root / "work"
            work_dir_ref = work_dir
            upgrade_backups = tmp_root / "upgrade-backups"

            if release_tar is not None:
                _extract_release_tar_into(release_tar, new_release_dir)
            else:
                _stage_full_release_tree(repo_root, new_release_dir)

            # Copy new_release_dir into work_dir and downgrade its compose file + .env to pre-Batch-3 full-inline
            shutil.copytree(new_release_dir, work_dir)
            _make_legacy_inline_compose_core(work_dir / "docker-compose.core.yml")

            _run_cmd(
                [
                    "bash",
                    str(work_dir / "scripts" / "standalone" / "init.sh"),
                    "--non-interactive",
                    "--skip-sandbox-build",
                    "--domain",
                    "localhost",
                ],
                cwd=work_dir,
                env=shell_env,
                timeout=90,
            )
            env_file = work_dir / ".env"
            legacy_env_text = _remove_env_keys(
                env_file.read_text(encoding="utf-8"),
                _LEGACY_STRIP_STORAGE_KEYS,
            )
            legacy_env_text = _rewrite_env_keys(
                legacy_env_text,
                {
                    "COMPOSE_PROJECT_NAME": project_name,
                    "SANDBOX_DOCKER_NETWORK": f"{project_name}_sandbox",
                    "DALTON_CORE_INTERNAL_SUBNET": subnet,
                    "DALTON_EDGE_PORT": str(edge_port),
                    "PUBLIC_APP_URL": f"http://127.0.0.1:{edge_port}",
                    "SERVER_BASE_URL": f"http://127.0.0.1:{edge_port}",
                    "DALTON_BACKEND_IMAGE": scenario_backend_img,
                    "DALTON_EDGE_IMAGE": scenario_edge_img,
                    "DALTON_AUTH_MODE": "oss",
                    "DALTON_ALLOW_DEV_OSS_AUTH": "1",
                    "HOST_MODE": "oss",
                    _lib.OWNER_SECRET_ENV_KEY: owner_secret,
                },
            )
            env_file.write_text(legacy_env_text, encoding="utf-8")
            os.chmod(env_file, 0o600)
            cfg_env = _lib.load_env_file(env_file)
            db_user = cfg_env.get("DB_USER") or "postgres"
            db_name = cfg_env.get("DB_NAME") or "postgres"
            assert not any(k in cfg_env for k in _LEGACY_STRIP_STORAGE_KEYS), (
                f"Legacy .env must omit STORAGE_* keys, found: {[k for k in _LEGACY_STRIP_STORAGE_KEYS if k in cfg_env]}"
            )

            compose_files = [
                work_dir / "docker-compose.yml",
                work_dir / "docker-compose.core.yml",
            ]
            compose_files_str = ":".join(str(p) for p in compose_files)
            compose_cmd = _build_compose_cmd(project_name, work_dir, compose_files, env_file)
            edge_url = f"http://127.0.0.1:{edge_port}"

            # Start legacy full-inline stack
            _run_cmd([*compose_cmd, "up", "-d"], cwd=work_dir, env=shell_env, timeout=240)
            _wait_for_backend_health(compose_cmd, work_dir, shell_env, timeout=120.0)
            _lib.wait_for_http_ready(f"{edge_url}/api/v1/auth/cli", timeout=60.0)

            pre_main = _inspect_s3_bucket_in_backend(compose_cmd, work_dir, shell_env, bucket="dalton-storage")
            assert not pre_main["exists"], (
                f"Legacy inline install should not have dalton-storage before upgrade: {pre_main}"
            )
            pre_aux = _inspect_s3_bucket_in_backend(compose_cmd, work_dir, shell_env, bucket="chat-uploads")
            assert pre_aux["exists"], f"Legacy inline install missing chat-uploads: {pre_aux}"

            # Seed pre-upgrade inline workspace file + chat upload
            ws_id = _seed_scenario_user_and_workspace(
                edge_url, owner_headers, compose_cmd, work_dir, shell_env, db_user, db_name, "b6s4-upg-ws"
            )
            old_inline_text = "DALTON_B6S4_LEGACY_INLINE_FILE_BEFORE_UPGRADE\n" * 40
            old_inline_meta = _write_workspace_file_in_backend(
                compose_cmd,
                work_dir,
                shell_env,
                workspace_id=ws_id,
                user_id=LOCAL_DEV_USER,
                file_path="legacy/inline_before_upgrade.txt",
                content_text=old_inline_text,
                mode="inline",
            )
            assert not old_inline_meta["is_storage_enabled"]
            assert old_inline_meta["has_inline_text"] and old_inline_meta["blob_sha256"] is None

            chat_payload = b"DALTON_B6S4_LEGACY_CHAT_UPLOAD_BEFORE_UPGRADE\n" * 32
            chat_meta = _upload_scenario_chat_attachment(
                edge_url,
                owner_headers,
                compose_cmd,
                work_dir,
                shell_env,
                db_user,
                db_name,
                ws_id,
                "legacy_chat_upload.txt",
                chat_payload,
            )

            # Run in-place upgrade from the new release, with poisoned shell STORAGE_* env vars
            # to verify upgrade.sh refreshes ENV_UNSET_ARGS after replacing compose files.
            upgrade_env = dict(shell_env)
            upgrade_env["STORAGE_PROVIDER"] = "none"
            upgrade_env["STORAGE_BUCKET_NAME"] = "poison-shell-bucket-must-not-shadow"
            upgrade_cmd = [
                "bash",
                str(new_release_dir / "scripts" / "standalone" / "upgrade.sh"),
                "--work-dir",
                str(work_dir),
                "--backup-dir",
                str(upgrade_backups),
                "--compose-files",
                compose_files_str,
                "--project-name",
                project_name,
                "--build-arg",
                "INSTALL_BROWSER_CRAWLER=false",
            ]
            if release_tar is not None:
                upgrade_cmd.extend(["--release-tar", str(release_tar)])
            else:
                upgrade_cmd.extend(["--release-dir", str(new_release_dir)])

            _run_cmd(upgrade_cmd, cwd=new_release_dir, env=upgrade_env, timeout=900)

            # Verify pre-upgrade backup captured old inline stack (chat_upload only, no general bucket)
            pre_backups = sorted(p for p in upgrade_backups.glob("dalton-backup-*") if p.is_dir())
            assert len(pre_backups) == 1, f"Expected 1 pre-upgrade backup, got {pre_backups}"
            pre_manifest = _read_minio_manifest_from_backup(pre_backups[0])
            pre_targets = pre_manifest.get("targets") or {}
            assert "general" not in pre_targets, (
                f"Pre-upgrade backup from legacy inline stack should not include general bucket: {pre_targets}"
            )
            assert (pre_targets.get("chat_upload") or {}).get("bucket") == "chat-uploads", (
                f"Pre-upgrade backup missing chat-uploads target: {pre_targets}"
            )

            # Verify post-upgrade: dalton-storage created with ROLE_MAIN rules, chat upload intact
            _wait_for_backend_health(compose_cmd, work_dir, shell_env, timeout=120.0)
            _lib.wait_for_http_ready(f"{edge_url}/api/v1/auth/cli", timeout=60.0)

            post_main = _inspect_s3_bucket_in_backend(compose_cmd, work_dir, shell_env, bucket="dalton-storage")
            assert post_main["exists"] and post_main["versioning"] == "Enabled", (
                f"Expected upgrade minio-init to create versioned dalton-storage: {post_main}"
            )
            assert "avatars/*" in post_main["policy"], (
                f"Expected avatars/* policy on upgraded dalton-storage: {post_main['policy']!r}"
            )
            post_aux = _inspect_s3_bucket_in_backend(compose_cmd, work_dir, shell_env, bucket="chat-uploads")
            assert chat_meta["object_key"] in post_aux["objects"], (
                f"Pre-upgrade chat upload missing after upgrade: {post_aux['objects']}"
            )
            assert post_aux["objects"][chat_meta["object_key"]]["sha256"] == chat_meta["sha256"]

            # 1) Old inline file remains readable through the production read ladder
            old_readback = _read_workspace_file_in_backend(
                compose_cmd,
                work_dir,
                shell_env,
                workspace_id=ws_id,
                user_id=LOCAL_DEV_USER,
                file_path="legacy/inline_before_upgrade.txt",
            )
            assert old_readback["is_storage_enabled"] and old_readback["bucket_name"] == "dalton-storage", (
                f"Expected upgraded backend to enable dalton-storage: {old_readback}"
            )
            assert old_readback["sha256"] == old_inline_meta["sha256"] and old_readback["has_inline_text"], (
                f"Old inline file readback mismatch after upgrade: {old_readback}"
            )

            # 2) New workspace file writes into dalton-storage main bucket and reads back identically
            new_blob_text = "DALTON_B6S4_NEW_MAIN_BUCKET_FILE_AFTER_UPGRADE\n" * 40
            new_blob_meta = _write_workspace_file_in_backend(
                compose_cmd,
                work_dir,
                shell_env,
                workspace_id=ws_id,
                user_id=LOCAL_DEV_USER,
                file_path="upgraded/main_bucket_after_upgrade.txt",
                content_text=new_blob_text,
                mode="blob",
            )
            assert new_blob_meta["blob_sha256"] == new_blob_meta["sha256"] and not new_blob_meta["has_inline_text"]
            post_main_objs = _inspect_s3_bucket_in_backend(compose_cmd, work_dir, shell_env, bucket="dalton-storage")["objects"]
            assert new_blob_meta["blob_key"] in post_main_objs, (
                f"New post-upgrade file blob not found in dalton-storage: {post_main_objs}"
            )
            assert post_main_objs[new_blob_meta["blob_key"]]["sha256"] == new_blob_meta["sha256"]

            log(
                "[scenario:inline-upgrade] PASS (legacy inline file readable, minio-init created "
                "dalton-storage, new writes stored in main bucket, pre-upgrade chat upload intact)."
            )
    finally:
        if compose_cmd and work_dir_ref is not None:
            _teardown_compose_project(compose_cmd, work_dir_ref, shell_env, project_name)
        # Clean up ONLY image tags created by this scenario
        for repo in (backend_repo, edge_repo):
            tags_proc = subprocess.run(
                ["docker", "images", repo, "--format", "{{.Repository}}:{{.Tag}}"],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            for tag in (t.strip() for t in (tags_proc.stdout or "").splitlines() if t.strip()):
                if tag.startswith(STORAGE_SCENARIO_PREFIX):
                    subprocess.run(["docker", "rmi", "-f", tag], capture_output=True, check=False, timeout=30)
        after_crawler_tags = set(
            subprocess.check_output(
                ["docker", "images", "dalton-core-crawler", "--format", "{{.Repository}}:{{.Tag}}"],
                text=True,
                timeout=30,
            ).splitlines()
        )
        for new_tag in sorted(after_crawler_tags - existing_crawler_tags):
            if ":pre-upgrade-" in new_tag:
                subprocess.run(["docker", "rmi", "-f", new_tag], capture_output=True, check=False, timeout=30)


def run_scenario_external_unversioned_main_backup_restore(
    repo_root: Path,
    *,
    force_build: bool = False,
) -> None:
    """Scenario 3: External unversioned S3 main bucket (2nd MinIO container) + built-in aux -> backup -> clear prefix -> restore -> other prefix intact."""
    run_id = f"{os.getpid()}-{secrets.token_hex(3)}"
    project_name = f"{STORAGE_SCENARIO_PREFIX}ext-{run_id}"
    ext_container = f"{STORAGE_SCENARIO_PREFIX}extminio-{run_id}"
    ext_volume = f"{STORAGE_SCENARIO_PREFIX}extminio-vol-{run_id}"
    ext_network = f"{STORAGE_SCENARIO_PREFIX}extnet-{run_id}"
    ext_bucket = "ext-main-bucket"
    ext_prefix = "staging/"
    other_prefix_key = "other-env/keep-me.txt"
    other_prefix_payload = b"DALTON_B6S4_OTHER_PREFIX_DO_NOT_TOUCH\n" * 32
    other_prefix_sha = hashlib.sha256(other_prefix_payload).hexdigest()

    edge_port = _find_free_loopback_port()
    subnet = _pick_unused_subnet()
    owner_secret = secrets.token_hex(32)
    owner_headers = _lib.oss_owner_headers(owner_secret=owner_secret)
    ext_ak = f"extak{secrets.token_hex(8)}"
    ext_sk = f"extsk{secrets.token_hex(16)}"
    shell_env = _clean_compose_shell_env()
    minio_image = _resolve_minio_image(repo_root)

    log(
        f"[scenario:external-main] Starting (project={project_name}, ext_container={ext_container}, "
        f"port={edge_port}, subnet={subnet}, prefix={ext_prefix!r})..."
    )
    _ensure_base_images(repo_root, force_build=force_build)

    compose_cmd: list[str] = []
    work_dir_ref: Path | None = None
    try:
        # 1. Start independent second MinIO container simulating an external unversioned S3 service
        _run_cmd(["docker", "network", "create", ext_network], cwd=repo_root, timeout=30)
        _run_cmd(["docker", "volume", "create", ext_volume], cwd=repo_root, timeout=30)
        _run_cmd(
            [
                "docker",
                "run",
                "-d",
                "--name",
                ext_container,
                "--network",
                ext_network,
                "--network-alias",
                "ext-s3",
                "-v",
                f"{ext_volume}:/data",
                "-e",
                f"MINIO_ROOT_USER={ext_ak}",
                "-e",
                f"MINIO_ROOT_PASSWORD={ext_sk}",
                minio_image,
                "server",
                "/data",
            ],
            cwd=repo_root,
            timeout=120,
        )
        _wait_for_minio_container_ready(ext_container, timeout=60.0)

        # Pre-create unversioned external bucket and seed an object under another prefix (`other-env/`)
        _run_ext_s3_helper(
            ext_network,
            "http://ext-s3:9000",
            ext_ak,
            ext_sk,
            """
import os, boto3
from botocore.config import Config
c = boto3.client(
    "s3",
    endpoint_url=os.environ["B6_EXT_EP"],
    aws_access_key_id=os.environ["B6_EXT_AK"],
    aws_secret_access_key=os.environ["B6_EXT_SK"],
    region_name="us-east-1",
    config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
)
bucket = os.environ["B6_EXT_BUCKET"]
c.create_bucket(Bucket=bucket)
c.put_object(
    Bucket=bucket,
    Key=os.environ["B6_OTHER_KEY"],
    Body=os.environ["B6_OTHER_BODY"].encode("utf-8"),
    ContentType="text/plain",
)
ver = c.get_bucket_versioning(Bucket=bucket)
assert not ver.get("Status"), f"Expected unversioned external bucket, got {ver}"
""",
            extra_env={
                "B6_EXT_BUCKET": ext_bucket,
                "B6_OTHER_KEY": other_prefix_key,
                "B6_OTHER_BODY": other_prefix_payload.decode("utf-8"),
            },
        )

        with tempfile.TemporaryDirectory(prefix="b6s4-ext-") as tmpdir:
            tmp_root = Path(tmpdir)
            work_dir = tmp_root / "work"
            work_dir_ref = work_dir
            backups_root = tmp_root / "backups"
            passphrase_file = tmp_root / "backup.pass"
            passphrase_file.write_text(f"b6s4-ext-pass-{secrets.token_hex(16)}\n", encoding="utf-8")
            os.chmod(passphrase_file, 0o600)

            _prepare_clean_restore_dir(repo_root, work_dir)
            ext_overlay = work_dir / "docker-compose.ext-s3.yml"
            ext_overlay.write_text(
                "services:\n"
                "  backend:\n"
                "    networks:\n"
                "      - core_internal\n"
                "      - sandbox-net\n"
                "      - ext_s3_net\n"
                "  minio-init:\n"
                "    networks:\n"
                "      - core_internal\n"
                "      - ext_s3_net\n"
                "networks:\n"
                "  ext_s3_net:\n"
                "    external: true\n"
                f"    name: {ext_network}\n",
                encoding="utf-8",
            )

            _run_cmd(
                [
                    "bash",
                    str(work_dir / "scripts" / "standalone" / "init.sh"),
                    "--non-interactive",
                    "--skip-sandbox-build",
                    "--domain",
                    "localhost",
                ],
                cwd=work_dir,
                env=shell_env,
                timeout=90,
            )
            env_file = work_dir / ".env"
            env_file.write_text(
                _rewrite_env_keys(
                    env_file.read_text(encoding="utf-8"),
                    {
                        "COMPOSE_PROJECT_NAME": project_name,
                        "SANDBOX_DOCKER_NETWORK": f"{project_name}_sandbox",
                        "DALTON_CORE_INTERNAL_SUBNET": subnet,
                        "DALTON_EDGE_PORT": str(edge_port),
                        "PUBLIC_APP_URL": f"http://127.0.0.1:{edge_port}",
                        "SERVER_BASE_URL": f"http://127.0.0.1:{edge_port}",
                        "STORAGE_PROVIDER": "s3",
                        "STORAGE_ENDPOINT_URL": "http://ext-s3:9000",
                        "STORAGE_BUCKET_NAME": ext_bucket,
                        "STORAGE_ACCESS_KEY_ID": ext_ak,
                        "STORAGE_SECRET_ACCESS_KEY": ext_sk,
                        "STORAGE_REGION": "us-east-1",
                        "STORAGE_ADDRESSING_STYLE": "path",
                        "STORAGE_KEY_PREFIX": ext_prefix,
                        "DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL": "http://minio:9000",
                        "DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME": "chat-uploads",
                        "DALTON_AUTH_MODE": "oss",
                        "DALTON_ALLOW_DEV_OSS_AUTH": "1",
                        "HOST_MODE": "oss",
                        _lib.OWNER_SECRET_ENV_KEY: owner_secret,
                    },
                ),
                encoding="utf-8",
            )
            os.chmod(env_file, 0o600)
            cfg_env = _lib.load_env_file(env_file)
            db_user = cfg_env.get("DB_USER") or "postgres"
            db_name = cfg_env.get("DB_NAME") or "postgres"

            compose_files = [
                work_dir / "docker-compose.yml",
                work_dir / "docker-compose.core.yml",
                ext_overlay,
            ]
            compose_files_str = ":".join(str(p) for p in compose_files)
            compose_cmd = _build_compose_cmd(project_name, work_dir, compose_files, env_file)
            edge_url = f"http://127.0.0.1:{edge_port}"

            # 2. Start hybrid stack and confirm minio-init skipped external main bucket (kept unversioned)
            _run_cmd([*compose_cmd, "up", "-d"], cwd=work_dir, env=shell_env, timeout=240)
            _wait_for_backend_health(compose_cmd, work_dir, shell_env, timeout=120.0)
            _lib.wait_for_http_ready(f"{edge_url}/api/v1/auth/cli", timeout=60.0)

            ext_pre = _inspect_s3_bucket_in_backend(
                compose_cmd,
                work_dir,
                shell_env,
                bucket=ext_bucket,
                endpoint_url="http://ext-s3:9000",
                access_key=ext_ak,
                secret_key=ext_sk,
            )
            assert ext_pre["exists"] and not ext_pre["versioning"], (
                f"Expected external bucket to stay unversioned after minio-init: {ext_pre}"
            )
            builtin_main = _inspect_s3_bucket_in_backend(compose_cmd, work_dir, shell_env, bucket="dalton-storage")
            assert not builtin_main["exists"], (
                f"Built-in MinIO should not create dalton-storage when external main is configured: {builtin_main}"
            )

            # 3. Seed workspace file in external main bucket (under staging/) + chat upload in built-in aux bucket
            ws_id = _seed_scenario_user_and_workspace(
                edge_url, owner_headers, compose_cmd, work_dir, shell_env, db_user, db_name, "b6s4-ext-ws"
            )
            ws_text = "DALTON_B6S4_EXTERNAL_UNVERSIONED_MAIN_PAYLOAD\n" * 64
            ws_meta = _write_workspace_file_in_backend(
                compose_cmd,
                work_dir,
                shell_env,
                workspace_id=ws_id,
                user_id=LOCAL_DEV_USER,
                file_path="external/unversioned_main.txt",
                content_text=ws_text,
                mode="blob",
            )
            assert ws_meta["bucket_name"] == ext_bucket and ws_meta["endpoint_url"] == "http://ext-s3:9000"
            expected_prefixed_key = f"{ext_prefix}{ws_meta['blob_key']}"

            chat_payload = b"DALTON_B6S4_HYBRID_BUILTIN_AUX_CHAT\n" * 64
            chat_meta = _upload_scenario_chat_attachment(
                edge_url,
                owner_headers,
                compose_cmd,
                work_dir,
                shell_env,
                db_user,
                db_name,
                ws_id,
                "hybrid_aux_sentinel.txt",
                chat_payload,
            )

            orig_counts = _snapshot_storage_db_counts(compose_cmd, work_dir, shell_env, db_user, db_name)
            orig_ext_prefix_objs = _inspect_s3_bucket_in_backend(
                compose_cmd,
                work_dir,
                shell_env,
                bucket=ext_bucket,
                prefix=ext_prefix,
                endpoint_url="http://ext-s3:9000",
                access_key=ext_ak,
                secret_key=ext_sk,
            )["objects"]
            orig_aux_objs = _inspect_s3_bucket_in_backend(compose_cmd, work_dir, shell_env, bucket="chat-uploads")["objects"]
            assert expected_prefixed_key in orig_ext_prefix_objs, (
                f"Expected {expected_prefixed_key!r} under external bucket prefix {ext_prefix!r}: {orig_ext_prefix_objs}"
            )
            assert chat_meta["object_key"] in orig_aux_objs

            # 4. Run backup.sh (external unversioned main + built-in aux)
            _run_cmd(
                [
                    "bash",
                    str(work_dir / "scripts" / "standalone" / "backup.sh"),
                    "--work-dir",
                    str(work_dir),
                    "--output-dir",
                    str(backups_root),
                    "--retain",
                    "2",
                    "--env-passphrase-file",
                    str(passphrase_file),
                    "--compose-files",
                    compose_files_str,
                    "--project-name",
                    project_name,
                ],
                cwd=work_dir,
                env=shell_env,
                timeout=300,
            )
            backup_dirs = sorted(p for p in backups_root.glob("dalton-backup-*") if p.is_dir())
            assert len(backup_dirs) == 1, f"Expected 1 backup dir, got {backup_dirs}"
            backup_dir = backup_dirs[0]
            minio_manifest = _read_minio_manifest_from_backup(backup_dir)
            targets = minio_manifest.get("targets") or {}
            assert (targets.get("general") or {}).get("bucket") == ext_bucket
            assert (targets.get("general") or {}).get("key_prefix") == ext_prefix
            assert (targets.get("chat_upload") or {}).get("bucket") == "chat-uploads"
            archived_keys = {(o["bucket"], o["key"]) for o in (minio_manifest.get("objects") or [])}
            assert (ext_bucket, expected_prefixed_key) in archived_keys
            assert (ext_bucket, other_prefix_key) not in archived_keys, (
                f"Backup must not include objects outside prefix {ext_prefix!r}: {archived_keys}"
            )

            # 5. Wipe local compose stack (PG + built-in MinIO), verify restore refuses while staging/ is non-empty
            _teardown_compose_project(compose_cmd, work_dir, shell_env, project_name)

            nonempty_proc = _run_cmd(
                [
                    "bash",
                    str(work_dir / "scripts" / "standalone" / "restore.sh"),
                    "--work-dir",
                    str(work_dir),
                    "--backup-dir",
                    str(backup_dir),
                    "--compose-files",
                    compose_files_str,
                    "--project-name",
                    project_name,
                    "--env-passphrase-file",
                    str(passphrase_file),
                    "--replace-env",
                    "--skip-edge-build",
                ],
                cwd=work_dir,
                env=shell_env,
                check=False,
                timeout=180,
            )
            assert nonempty_proc.returncode != 0, (
                "restore.sh must refuse when external main bucket target prefix is not empty!"
            )
            assert "NOT empty" in (nonempty_proc.stderr or ""), (
                f"Expected non-empty prefix refusal message, got:\n{(nonempty_proc.stderr or '')[-800:]}"
            )
            # Clean any containers started during preflight before clearing prefix
            _teardown_compose_project(compose_cmd, work_dir, shell_env, project_name)

            # 6. Clear ONLY `staging/` prefix in external bucket (keeping `other-env/keep-me.txt` untouched)
            _run_ext_s3_helper(
                ext_network,
                "http://ext-s3:9000",
                ext_ak,
                ext_sk,
                """
import os, boto3
from botocore.config import Config
c = boto3.client(
    "s3",
    endpoint_url=os.environ["B6_EXT_EP"],
    aws_access_key_id=os.environ["B6_EXT_AK"],
    aws_secret_access_key=os.environ["B6_EXT_SK"],
    region_name="us-east-1",
    config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
)
bucket = os.environ["B6_EXT_BUCKET"]
prefix = os.environ["B6_EXT_PREFIX"]
for page in c.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
    for entry in page.get("Contents") or []:
        c.delete_object(Bucket=bucket, Key=entry["Key"])
""",
                extra_env={"B6_EXT_BUCKET": ext_bucket, "B6_EXT_PREFIX": ext_prefix},
            )

            # 7. Restore: succeeds even with `other-env/keep-me.txt` present in the same external bucket
            _run_cmd(
                [
                    "bash",
                    str(work_dir / "scripts" / "standalone" / "restore.sh"),
                    "--work-dir",
                    str(work_dir),
                    "--backup-dir",
                    str(backup_dir),
                    "--compose-files",
                    compose_files_str,
                    "--project-name",
                    project_name,
                    "--env-passphrase-file",
                    str(passphrase_file),
                    "--replace-env",
                    "--skip-edge-build",
                ],
                cwd=work_dir,
                env=shell_env,
                timeout=360,
            )
            _wait_for_backend_health(compose_cmd, work_dir, shell_env, timeout=120.0)
            _lib.wait_for_http_ready(f"{edge_url}/api/v1/auth/cli", timeout=60.0)

            # 8. Verify DB, staging/ objects, chat-uploads objects, AND other-env/keep-me.txt untouched
            restored_counts = _snapshot_storage_db_counts(compose_cmd, work_dir, shell_env, db_user, db_name)
            assert restored_counts == orig_counts, (
                f"DB counts mismatch after hybrid restore: {restored_counts} != {orig_counts}"
            )
            restored_ext_all = _inspect_s3_bucket_in_backend(
                compose_cmd,
                work_dir,
                shell_env,
                bucket=ext_bucket,
                endpoint_url="http://ext-s3:9000",
                access_key=ext_ak,
                secret_key=ext_sk,
            )["objects"]
            restored_ext_prefix = {k: v for k, v in restored_ext_all.items() if k.startswith(ext_prefix)}
            assert restored_ext_prefix == orig_ext_prefix_objs, (
                f"External prefix objects mismatch:\n  orig={orig_ext_prefix_objs}\n  restored={restored_ext_prefix}"
            )
            assert other_prefix_key in restored_ext_all, (
                f"Other-prefix object {other_prefix_key!r} disappeared during restore: {restored_ext_all}"
            )
            assert restored_ext_all[other_prefix_key]["sha256"] == other_prefix_sha, (
                f"Other-prefix object SHA-256 changed: {restored_ext_all[other_prefix_key]}"
            )

            restored_aux_objs = _inspect_s3_bucket_in_backend(compose_cmd, work_dir, shell_env, bucket="chat-uploads")["objects"]
            assert restored_aux_objs == orig_aux_objs, (
                f"Built-in aux bucket mismatch:\n  orig={orig_aux_objs}\n  restored={restored_aux_objs}"
            )
            readback = _read_workspace_file_in_backend(
                compose_cmd,
                work_dir,
                shell_env,
                workspace_id=ws_id,
                user_id=LOCAL_DEV_USER,
                file_path="external/unversioned_main.txt",
            )
            assert readback["sha256"] == ws_meta["sha256"] and readback["bucket_name"] == ext_bucket, (
                f"Restored external-main workspace file readback mismatch: {readback}"
            )
            log(
                f"[scenario:external-main] PASS (prefix={ext_prefix!r} restored={len(restored_ext_prefix)} obj, "
                f"other-prefix={other_prefix_key!r} intact, aux={len(restored_aux_objs)} obj)."
            )
    finally:
        if compose_cmd and work_dir_ref is not None:
            _teardown_compose_project(compose_cmd, work_dir_ref, shell_env, project_name)
        subprocess.run(["docker", "rm", "-f", ext_container], capture_output=True, check=False, timeout=30)
        subprocess.run(["docker", "volume", "rm", "-f", ext_volume], capture_output=True, check=False, timeout=30)
        subprocess.run(["docker", "network", "rm", ext_network], capture_output=True, check=False, timeout=30)


def _parse_cli_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Standalone Core Batch 6 acceptance checks and Batch 3 storage real-stack scenarios."
    )
    parser.add_argument(
        "--scenario",
        choices=(*STORAGE_SCENARIO_NAMES, "all-storage"),
        default="",
        help=(
            "Run an independent real-stack storage scenario "
            "(dual-bucket | inline-upgrade | external-main | all-storage). "
            "Omit to run the default CI Batch 6 suite."
        ),
    )
    parser.add_argument(
        "--work-dir",
        default="",
        help="Repository / release root directory (default: repo root for --scenario mode).",
    )
    parser.add_argument(
        "--release-tar",
        default="",
        help="Optional packaged release tarball for --scenario inline-upgrade.",
    )
    parser.add_argument(
        "--build",
        action="store_true",
        help="Force rebuilding local standalone core images before running --scenario.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    t0 = time.monotonic()
    args = _parse_cli_args(argv)
    if args.scenario:
        repo_root = (
            Path(args.work_dir).resolve()
            if args.work_dir
            else Path(__file__).resolve().parents[3]
        )
        raw_tar = args.release_tar or os.environ.get("STANDALONE_RELEASE_TAR", "").strip()
        release_tar = Path(raw_tar).resolve() if raw_tar else None
        if release_tar is not None:
            assert release_tar.is_file(), f"Release tarball not found: {release_tar}"

        selected = (
            STORAGE_SCENARIO_NAMES
            if args.scenario == "all-storage"
            else (args.scenario,)
        )
        for name in selected:
            if name == "dual-bucket":
                run_scenario_dual_bucket_backup_restore(repo_root, force_build=args.build)
            elif name == "inline-upgrade":
                run_scenario_inline_upgrade_to_main_bucket(
                    repo_root,
                    release_tar=release_tar,
                    force_build=args.build,
                )
            elif name == "external-main":
                run_scenario_external_unversioned_main_backup_restore(
                    repo_root,
                    force_build=args.build,
                )
        elapsed = time.monotonic() - t0
        log(f"STORAGE SCENARIO(S) PASSED ({', '.join(selected)}) in {elapsed:.1f}s.")
        return 0

    ctx = _lib.ComposeContext.from_environment()
    env_file = ctx.work_dir / ".env"
    original_env_bytes = env_file.read_bytes()

    check_init_tls_modes(ctx)
    check_loopback_ports_caddy_adapt_and_custom_tls(ctx)
    sentinel = seed_sentinel_data(ctx)

    try:
        ca_pem, _http_port, https_port = check_internal_ca_https_and_boundaries(ctx)

        with tempfile.TemporaryDirectory(prefix="b6-backups-") as btmp:
            btmp_path = Path(btmp)
            backups_root = btmp_path / "backups"
            passphrase_file = btmp_path / "backup.pass"
            b6_passphrase = "b6-ci-ephemeral-passphrase-0123456789"
            _lib.record_runtime_secret("B6_BACKUP_PASSPHRASE", b6_passphrase)
            passphrase_file.write_text(f"{b6_passphrase}\n", encoding="utf-8")
            os.chmod(passphrase_file, 0o600)

            latest_backup = check_backup_script(ctx, backups_root, passphrase_file, ca_pem)
            check_restore_on_clean_stack(ctx, latest_backup, passphrase_file, sentinel, ca_pem)

        check_upgrade_same_version(ctx, sentinel, ca_pem, https_port)
    finally:
        # Restore primary stack .env & edge back to loopback HTTP mode for clean handoff
        env_file.write_bytes(original_env_bytes)
        os.chmod(env_file, 0o600)
        ctx.compose("up", "-d", "--no-deps", "--force-recreate", "edge", check=False)
        try:
            _lib.wait_for_http_ready(f"{ctx.edge_url}/__probe/health", timeout=60.0)
        except TimeoutError:
            log("WARN: edge did not return to loopback readiness during teardown cleanup.")

    elapsed = time.monotonic() - t0
    log(f"ALL BATCH 6 CHECKS PASSED in {elapsed:.1f}s.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
