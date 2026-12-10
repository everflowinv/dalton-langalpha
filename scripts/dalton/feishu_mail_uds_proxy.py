"""Parent-process local UDS read-only Feishu mail proxy (§4.1(2) items 3-5).

Holds ``user_access_token``, ``tenant_access_token``, ``mail_exchange_handle``, and
``DALTON_BRIDGE_ADMIN_TOKEN`` strictly in host parent-process memory. Exposes a
``0600`` Unix Domain Socket accepting only four read-only Feishu Mail v1 actions
(``list_folders``, ``list_messages``, ``get_message``, ``get_attachment_download_url``)
plus ``check_epoch`` (for pre-commit epoch verification).

- Personal mailbox path is permanently locked to ``"me"``.
- Public mailbox path is permanently locked to ``public_mailbox["mailbox_id"]``.
- Any write or unrecognized action is rejected with HTTP-equivalent status ``403``.
- User and tenant tokens renew independently against
  ``POST /api/v1/dalton/internal/market-digest/mail-token`` when their real
  ``expires_at - now < 300s`` (or on ``401`` / ``99991663``).
- In user-mailbox modes, checks auth epoch liveness every 5 ``list_messages`` pages
  or every 60 seconds and on explicit ``check_epoch``; upon ``integration_epoch_revoked``,
  immediately wipes in-memory tokens and refuses all subsequent requests.
- Never logs tokens, secrets, signed download URLs, or mail bodies.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping
import hmac
import importlib.util
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import tempfile
import threading
import time
from typing import Any
from urllib.parse import quote, urlencode
import urllib.error
import urllib.request

logger = logging.getLogger(__name__)

FEISHU_MAIL_V1_BASE = "https://open.feishu.cn/open-apis/mail/v1"
_MAIL_TOKEN_EXCHANGE_PATH = "/api/v1/dalton/internal/market-digest/mail-token"
_ALLOWED_READONLY_ACTIONS: frozenset[str] = frozenset(
    {
        "list_folders",
        "list_messages",
        "get_message",
        "get_attachment_download_url",
        "check_epoch",
    }
)
_TOKEN_REFRESH_MARGIN_SECONDS = 300.0
_EPOCH_CHECK_PAGE_INTERVAL = 5
_EPOCH_CHECK_TIME_INTERVAL_SECONDS = 60.0
_ATTACHMENT_RATE_LIMIT_SECONDS = 1.0
_FEISHU_TOKEN_INVALID_CODES: frozenset[int] = frozenset({99991661, 99991663, 99991668})
_MAX_UDS_LINE_BYTES = 2 * 1024 * 1024
_MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024


def _load_reason_codes() -> tuple[Callable[[object], bool], str]:
    """Reason-code check shared with the attachment client (``research_runtime/scripts/feishu_mail_proxy_codes.py``)."""
    path = Path(__file__).resolve().parent / "research_runtime" / "scripts" / "feishu_mail_proxy_codes.py"
    spec = importlib.util.spec_from_file_location("_dalton_feishu_mail_proxy_codes", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.is_proxy_reason_code, str(mod.BACKEND_ERROR_CODE)


# Backend codes outside the shared list are reported as ``backend_error`` so free text never leaves the proxy.
_is_proxy_reason_code, _BACKEND_ERROR_CODE = _load_reason_codes()
_TRANSPORT_ERROR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


def _validate_segment(value: object, name: str) -> str:
    text = str(value or "").strip()
    if not text or any(ch in text for ch in ("/", "\\", "?", "#", "\r", "\n")) or ".." in text:
        raise ValueError(f"Invalid {name}")
    return text


def _local_transport_error(status: int, payload: Mapping[str, Any]) -> str | None:
    """Exception type name of a local request failure.

    Only ``_default_http_json``'s exception branch returns status 0 (an HTTP reply never does),
    so a remote body is never read as a local error.
    """
    if status != 0:
        return None
    name = payload.get("error")
    return name if isinstance(name, str) and _TRANSPORT_ERROR_NAME_RE.match(name) else None


def _backend_failure(status: int, payload: Mapping[str, Any], default_code: str) -> dict[str, Any]:
    """Proxy reply for a failed mail-token call: a known reason code plus a local transport detail.

    The backend puts its code at the top level or, for FastAPI ``HTTPException``, under
    ``detail``. Codes outside the shared list become ``backend_error``; messages are
    never forwarded.
    """
    code = payload.get("code")
    detail = payload.get("detail")
    if not (isinstance(code, str) and code) and isinstance(detail, Mapping):
        code = detail.get("code")
    if not (isinstance(code, str) and code):
        code = default_code
    out: dict[str, Any] = {
        "ok": False,
        "status": status or 502,
        "code": code if _is_proxy_reason_code(code) else _BACKEND_ERROR_CODE,
    }
    transport_error = _local_transport_error(status, payload)
    if transport_error:
        out["detail"] = transport_error
    return out


def _default_http_json(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str],
    body: Mapping[str, Any] | None = None,
    timeout: float = 25.0,
) -> tuple[int, dict[str, Any]]:
    data = (
        json.dumps(dict(body), ensure_ascii=False).encode("utf-8")
        if body is not None
        else None
    )
    req = urllib.request.Request(url, data=data, headers=dict(headers), method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(resp.status)
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        status = int(exc.code)
        raw = exc.read() if exc.fp is not None else b""
    except Exception as exc:
        return 0, {"code": -1, "error": type(exc).__name__}
    try:
        parsed = json.loads(raw.decode("utf-8"))
        if isinstance(parsed, dict):
            return status, parsed
    except Exception:
        pass
    return status, {"code": -1, "error": "non_json_response"}


def _default_http_bytes(
    url: str,
    *,
    headers: Mapping[str, str],
    timeout: float = 30.0,
    max_bytes: int = _MAX_ATTACHMENT_BYTES,
) -> tuple[int, bytes]:
    req = urllib.request.Request(url, headers=dict(headers), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = int(resp.status)
            raw_cl = ""
            if getattr(resp, "headers", None) is not None:
                raw_cl = str(resp.headers.get("Content-Length") or "").strip()
            expected_len = int(raw_cl) if raw_cl.isdigit() else None
            if expected_len is not None and expected_len > max_bytes:
                return 413, b""
            buf = bytearray()
            while len(buf) <= max_bytes:
                chunk = resp.read(min(65536, max_bytes + 1 - len(buf)))
                if not chunk:
                    break
                buf.extend(chunk)
            if len(buf) > max_bytes:
                return 413, b""
            raw = bytes(buf)
            if expected_len is not None and len(raw) < expected_len:
                return 502, b""
            remaining_len = getattr(resp, "length", None)
            if isinstance(remaining_len, int) and remaining_len > 0:
                return 502, b""
            if expected_len is None and not raw and not getattr(resp, "chunked", False):
                return 502, b""
            return status, raw
    except urllib.error.HTTPError as exc:
        return int(exc.code), b""
    except Exception:
        return 0, b""


class FeishuMailReadOnlyUdsProxy:
    """Thread-backed local UDS read-only proxy owned by the host parent process."""

    def __init__(
        self,
        mail_bundle: Mapping[str, Any],
        *,
        execution_id: str = "",
        backend_base_url: str = "",
        admin_token: str = "",
        admin_token_header: str = "",
        feishu_base_url: str = FEISHU_MAIL_V1_BASE,
        http_json_fn: Callable[..., tuple[int, dict[str, Any]]] | None = None,
        http_bytes_fn: Callable[..., tuple[int, bytes]] | None = None,
        clock_fn: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self._execution_id = str(execution_id or mail_bundle.get("execution_id") or "").strip()
        self._mode = str(mail_bundle.get("mode") or "").strip()
        self._run_mode = str(mail_bundle.get("run_mode") or "").strip()
        self._ingest_backend = str(mail_bundle.get("ingest_backend") or "").strip()
        self._production_source = str(mail_bundle.get("production_source") or "").strip()
        raw_shadow = mail_bundle.get("shadow_source")
        self._shadow_source = str(raw_shadow).strip() if isinstance(raw_shadow, str) and raw_shadow.strip() else None
        self._handle = str(mail_bundle.get("mail_exchange_handle") or "").strip()

        self._backend_base_url = str(backend_base_url or "").strip().rstrip("/")
        self._admin_token = str(admin_token or "").strip()
        self._admin_token_header = str(admin_token_header or "").strip()
        self._feishu_base_url = str(feishu_base_url or FEISHU_MAIL_V1_BASE).rstrip("/")
        self._http_json = http_json_fn or _default_http_json
        self._http_bytes = http_bytes_fn or _default_http_bytes
        self._clock = clock_fn or time.time
        self._sleep = sleep_fn or time.sleep

        user_mb = mail_bundle.get("user_mailbox")
        pub_mb = mail_bundle.get("public_mailbox")

        self._has_user = isinstance(user_mb, Mapping) and self._mode in ("dual_feishu", "user_only")
        self._has_public = isinstance(pub_mb, Mapping) and self._mode in ("dual_feishu", "public_only")

        self._user_token = str(user_mb.get("access_token") or "") if self._has_user else ""
        self._user_expires_at = float(user_mb.get("expires_at") or 0) if self._has_user else 0.0
        self._user_auth_epoch = int(user_mb.get("auth_epoch") or 0) if self._has_user else 0
        self._user_token_gen = int(user_mb.get("token_generation") or 0) if self._has_user else 0
        self._bound_provider_account_id = (
            str(user_mb.get("provider_account_id") or "").strip() if self._has_user else ""
        )
        # Fallback: decode non-secret binding claims from mail_exchange_handle body
        if self._has_user and (not self._bound_provider_account_id or self._user_auth_epoch <= 0):
            try:
                body_b64 = self._handle.split(".", 1)[0]
                pad = "=" * ((-len(body_b64)) % 4)
                claims = json.loads(base64.urlsafe_b64decode((body_b64 + pad).encode("ascii")).decode("utf-8"))
                if isinstance(claims, Mapping):
                    if not self._bound_provider_account_id:
                        self._bound_provider_account_id = str(claims.get("bound_provider_account_id") or "").strip()
                    if self._user_auth_epoch <= 0:
                        self._user_auth_epoch = int(claims.get("bound_auth_epoch") or 0)
            except Exception:
                pass

        self._tenant_token = str(pub_mb.get("tenant_access_token") or "") if self._has_public else ""
        self._tenant_expires_at = float(pub_mb.get("expires_at") or 0) if self._has_public else 0.0
        self._public_mailbox_id = str(pub_mb.get("mailbox_id") or "").strip() if self._has_public else ""

        self._session_secret = secrets.token_urlsafe(32)
        self._state_lock = threading.Lock()
        self._revoked = False
        self._list_pages_since_check = 0
        self._last_epoch_check_ts = self._clock()
        self._last_attachment_ts = 0.0

        self._sock_dir: Path | None = None
        self._sock_path: Path | None = None
        self._server_sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()

    @property
    def socket_path(self) -> str:
        return str(self._sock_path) if self._sock_path is not None else ""

    @property
    def session_secret(self) -> str:
        return self._session_secret

    @property
    def is_revoked(self) -> bool:
        with self._state_lock:
            return self._revoked

    def child_descriptor(self) -> dict[str, Any]:
        """Return token-free proxy descriptor passed to child via stdin."""
        return {
            "schema_version": 2,
            "execution_id": self._execution_id,
            "ingest_backend": self._ingest_backend,
            "mode": self._mode,
            "run_mode": self._run_mode,
            "production_source": self._production_source,
            "shadow_source": self._shadow_source,
            "uds_socket_path": self.socket_path,
            "session_secret": self._session_secret,
            "has_user_mailbox": self._has_user,
            "has_public_mailbox": self._has_public,
            "bound_auth_epoch": self._user_auth_epoch,
            "bound_provider_account_id": self._bound_provider_account_id,
        }

    def start(self) -> dict[str, Any]:
        """Bind 0600 UDS socket and start serving thread."""
        # Keep socket path short (<104 chars on macOS)
        tmp_dir = Path(tempfile.mkdtemp(prefix="dmd_", dir="/tmp"))
        os.chmod(tmp_dir, 0o700)
        sock_path = tmp_dir / "p.sock"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        os.chmod(sock_path, 0o600)
        srv.listen(16)
        srv.settimeout(0.25)

        self._sock_dir = tmp_dir
        self._sock_path = sock_path
        self._server_sock = srv
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._serve_loop,
            name="feishu-mail-uds-proxy",
            daemon=True,
        )
        self._thread.start()
        return self.child_descriptor()

    def stop(self) -> None:
        """Stop serving, wipe in-memory tokens, and remove the UDS socket."""
        self._stop_event.set()
        if self._server_sock is not None:
            try:
                self._server_sock.close()
            except OSError:
                pass
            self._server_sock = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        self._wipe_tokens()
        if self._sock_dir is not None:
            shutil.rmtree(self._sock_dir, ignore_errors=True)
            self._sock_dir = None
            self._sock_path = None

    def __enter__(self) -> FeishuMailReadOnlyUdsProxy:
        self.start()
        return self

    def __exit__(self, *args: Any) -> None:
        self.stop()

    def _wipe_tokens(self) -> None:
        with self._state_lock:
            self._user_token = ""
            self._tenant_token = ""
            self._handle = ""
            self._admin_token = ""

    def _mark_revoked(self, reason: str = "integration_epoch_revoked") -> None:
        with self._state_lock:
            already = self._revoked
            self._revoked = True
            self._user_token = ""
            self._tenant_token = ""
        if not already:
            logger.error(
                "ALARM: Feishu mail UDS proxy stopped fetch because personal authorization is no longer valid (reason=%s, backend=%s)",
                reason,
                self._ingest_backend,
            )

    def _serve_loop(self) -> None:
        srv = self._server_sock
        if srv is None:
            return
        while not self._stop_event.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(
                target=self._handle_conn,
                args=(conn,),
                name="feishu-mail-uds-conn",
                daemon=True,
            ).start()

    def _handle_conn(self, conn: socket.socket) -> None:
        try:
            conn.settimeout(30.0)
            buf = bytearray()
            while len(buf) < _MAX_UDS_LINE_BYTES:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                if b"\n" in chunk:
                    break
            raw_line = bytes(buf).split(b"\n", 1)[0]
            try:
                req = json.loads(raw_line.decode("utf-8"))
                if not isinstance(req, dict):
                    raise ValueError("expected JSON object")
            except Exception:
                resp = {"ok": False, "status": 400, "code": "invalid_request", "error": "Malformed JSON request"}
            else:
                resp = self.handle_request(req)
            out = (json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8")
            conn.sendall(out)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _call_backend_mail_token(
        self,
        *,
        refresh_user: bool = False,
        refresh_tenant: bool = False,
        check_only: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        with self._state_lock:
            if self._revoked:
                return 403, {"ok": False, "code": "integration_epoch_revoked"}
            handle = self._handle
            admin_tok = self._admin_token
            admin_hdr = self._admin_token_header
            base_url = self._backend_base_url
            seen_epoch = self._user_auth_epoch
            seen_gen = self._user_token_gen
        if not base_url or not admin_tok or not handle:
            return 503, {"ok": False, "code": "mail_token_exchange_unconfigured"}
        url = f"{base_url}{_MAIL_TOKEN_EXCHANGE_PATH}"
        if not admin_hdr:
            research_tok = os.environ.get("DALTON_RESEARCH_ADMIN_TOKEN", "").strip()
            if research_tok and hmac.compare_digest(admin_tok, research_tok):
                admin_hdr = "X-Dalton-Research-Admin-Token"
            else:
                admin_hdr = "X-Dalton-Bridge-Token"
        headers = {
            "Content-Type": "application/json",
            admin_hdr: admin_tok,
            "Authorization": f"Bearer {admin_tok}",
        }
        body: dict[str, Any] = {
            "mail_exchange_handle": handle,
            "refresh_user": bool(refresh_user),
            "refresh_tenant": bool(refresh_tenant),
            "check_only": bool(check_only),
        }
        if self._has_user:
            body["seen_auth_epoch"] = seen_epoch
            body["seen_token_generation"] = seen_gen
        status, payload = self._http_json("POST", url, headers=headers, body=body, timeout=20.0)
        if status == 403 and payload.get("code") == "integration_epoch_revoked":
            self._mark_revoked()
            return 403, {"ok": False, "code": "integration_epoch_revoked"}
        if status == 200 and payload.get("ok") is True:
            with self._state_lock:
                self._last_epoch_check_ts = self._clock()
                self._list_pages_since_check = 0
                um = payload.get("user_mailbox")
                if isinstance(um, Mapping) and um.get("access_token"):
                    self._user_token = str(um["access_token"])
                    self._user_expires_at = float(um.get("expires_at") or self._user_expires_at)
                    if um.get("token_generation") is not None:
                        self._user_token_gen = int(um["token_generation"])
                pm = payload.get("public_mailbox")
                if isinstance(pm, Mapping) and pm.get("tenant_access_token"):
                    self._tenant_token = str(pm["tenant_access_token"])
                    self._tenant_expires_at = float(pm.get("expires_at") or self._tenant_expires_at)
        return status, payload

    def _ensure_epoch_alive(self, *, force: bool = False) -> dict[str, Any] | None:
        """Check auth epoch liveness every 5 list_messages pages, every 60s, or when forced."""
        if not self._has_user:
            return None
        with self._state_lock:
            if self._revoked:
                return {"ok": False, "status": 403, "code": "integration_epoch_revoked"}
            now = self._clock()
            due = (
                force
                or self._list_pages_since_check >= _EPOCH_CHECK_PAGE_INTERVAL
                or (now - self._last_epoch_check_ts) >= _EPOCH_CHECK_TIME_INTERVAL_SECONDS
            )
            has_backend = bool(self._backend_base_url and self._admin_token and self._handle)
        if not due or not has_backend:
            return None
        status, payload = self._call_backend_mail_token(check_only=True)
        if status == 403 and payload.get("code") == "integration_epoch_revoked":
            return {"ok": False, "status": 403, "code": "integration_epoch_revoked"}
        if status != 200 or payload.get("ok") is not True:
            return _backend_failure(status, payload, "epoch_check_failed")
        return None

    def _get_token_for_mailbox(self, mailbox: str, *, force_refresh: bool = False) -> tuple[str | None, dict[str, Any] | None]:
        with self._state_lock:
            if self._revoked:
                return None, {"ok": False, "status": 403, "code": "integration_epoch_revoked"}
            now = self._clock()
            if mailbox == "user":
                if not self._has_user:
                    return None, {"ok": False, "status": 403, "code": "mailbox_not_allowed"}
                needs_refresh = force_refresh or (
                    self._user_expires_at > 0 and (self._user_expires_at - now) < _TOKEN_REFRESH_MARGIN_SECONDS
                )
                tok = self._user_token
            elif mailbox == "public":
                if not self._has_public:
                    return None, {"ok": False, "status": 403, "code": "mailbox_not_allowed"}
                needs_refresh = force_refresh or (
                    self._tenant_expires_at > 0 and (self._tenant_expires_at - now) < _TOKEN_REFRESH_MARGIN_SECONDS
                )
                tok = self._tenant_token
            else:
                return None, {"ok": False, "status": 403, "code": "mailbox_not_allowed"}

        if needs_refresh and self._backend_base_url and self._admin_token and self._handle:
            status, payload = self._call_backend_mail_token(
                refresh_user=(mailbox == "user"),
                refresh_tenant=(mailbox == "public"),
                check_only=False,
            )
            if status == 403 and payload.get("code") == "integration_epoch_revoked":
                return None, {"ok": False, "status": 403, "code": "integration_epoch_revoked"}
            if status != 200 or payload.get("ok") is not True:
                return None, _backend_failure(status, payload, "token_refresh_failed")
            with self._state_lock:
                tok = self._user_token if mailbox == "user" else self._tenant_token
        if not tok:
            return None, {"ok": False, "status": 403, "code": "token_unavailable"}
        return tok, None

    def _enforce_attachment_rate_limit(self) -> None:
        with self._state_lock:
            now = self._clock()
            wait = _ATTACHMENT_RATE_LIMIT_SECONDS - (now - self._last_attachment_ts)
            if wait > 0:
                self._last_attachment_ts = now + wait
            else:
                self._last_attachment_ts = now
                wait = 0.0
        if wait > 0:
            self._sleep(wait)

    def handle_request(self, req: Mapping[str, Any]) -> dict[str, Any]:
        """Handle one read-only proxy request (also callable directly in unit tests)."""
        provided_secret = str(req.get("session_secret") or "")
        if not provided_secret or not hmac.compare_digest(provided_secret, self._session_secret):
            return {"ok": False, "status": 401, "code": "invalid_session_secret"}

        with self._state_lock:
            if self._revoked:
                return {"ok": False, "status": 403, "code": "integration_epoch_revoked"}

        action = str(req.get("action") or "").strip()
        if action not in _ALLOWED_READONLY_ACTIONS:
            return {
                "ok": False,
                "status": 403,
                "code": "readonly_proxy_forbidden",
                "error": "Write or unsupported action rejected by read-only proxy.",
            }

        if action == "check_epoch":
            err = self._ensure_epoch_alive(force=True)
            if err is not None:
                return err
            return {"ok": True, "status": 200, "epoch_valid": True}

        mailbox = str(req.get("mailbox") or "").strip().lower()
        params = req.get("params")
        if params is None:
            params = {}
        if not isinstance(params, Mapping):
            return {"ok": False, "status": 400, "code": "invalid_params"}
        # Reject any attempt by child to override mailbox_id target
        if "mailbox_id" in params or "user_mailbox_id" in params:
            return {
                "ok": False,
                "status": 403,
                "code": "mailbox_override_forbidden",
            }

        if mailbox == "user":
            if not self._has_user:
                return {"ok": False, "status": 403, "code": "mailbox_not_allowed"}
            encoded_mailbox = "me"
        elif mailbox == "public":
            if not self._has_public or not self._public_mailbox_id:
                return {"ok": False, "status": 403, "code": "mailbox_not_allowed"}
            encoded_mailbox = quote(self._public_mailbox_id, safe="")
        else:
            return {"ok": False, "status": 403, "code": "mailbox_not_allowed"}

        # Periodic epoch liveness check on user-mailbox modes
        if action == "list_messages" and self._has_user:
            with self._state_lock:
                self._list_pages_since_check += 1
            err = self._ensure_epoch_alive(force=False)
            if err is not None:
                return err
        elif self._has_user:
            err = self._ensure_epoch_alive(force=False)
            if err is not None:
                return err

        # Build locked read-only Feishu Mail v1 GET URL
        try:
            if action == "list_folders":
                url = f"{self._feishu_base_url}/user_mailboxes/{encoded_mailbox}/folders"
            elif action == "list_messages":
                q: dict[str, Any] = {
                    "only_unread": "false",
                    "page_size": max(1, min(int(params.get("page_size") or 20), 20)),
                }
                if params.get("folder_id"):
                    q["folder_id"] = _validate_segment(params["folder_id"], "folder_id")
                if params.get("page_token"):
                    q["page_token"] = str(params["page_token"]).strip()
                url = f"{self._feishu_base_url}/user_mailboxes/{encoded_mailbox}/messages?{urlencode(q)}"
            elif action == "get_message":
                mid = quote(_validate_segment(params.get("message_id"), "message_id"), safe="")
                url = f"{self._feishu_base_url}/user_mailboxes/{encoded_mailbox}/messages/{mid}"
            elif action == "get_attachment_download_url":
                self._enforce_attachment_rate_limit()
                mid = quote(_validate_segment(params.get("message_id"), "message_id"), safe="")
                raw_aids = params.get("attachment_ids")
                if isinstance(raw_aids, str):
                    aids = [_validate_segment(raw_aids, "attachment_id")]
                elif isinstance(raw_aids, list) and raw_aids:
                    aids = [_validate_segment(a, "attachment_id") for a in raw_aids]
                else:
                    return {"ok": False, "status": 400, "code": "missing_attachment_ids"}
                qs = urlencode([("attachment_ids", a) for a in aids])
                url = f"{self._feishu_base_url}/user_mailboxes/{encoded_mailbox}/messages/{mid}/attachments/download_url?{qs}"
            else:
                return {"ok": False, "status": 403, "code": "readonly_proxy_forbidden"}
        except (ValueError, TypeError):
            return {"ok": False, "status": 400, "code": "invalid_params"}

        for attempt in range(2):
            tok, tok_err = self._get_token_for_mailbox(mailbox, force_refresh=(attempt == 1))
            if tok_err is not None:
                return tok_err
            assert tok is not None
            headers = {
                "Authorization": f"Bearer {tok}",
                "Accept": "application/json",
            }
            status, payload = self._http_json("GET", url, headers=headers, timeout=25.0)
            raw_code = payload.get("code")
            feishu_code: int | None = None
            if isinstance(raw_code, int) and not isinstance(raw_code, bool):
                feishu_code = raw_code
            token_invalid = status == 401 or (feishu_code in _FEISHU_TOKEN_INVALID_CODES)
            if token_invalid and attempt == 0:
                continue
            if status >= 400 or (feishu_code is not None and feishu_code != 0):
                upstream_err: dict[str, Any] = {
                    "ok": False,
                    "status": status or 502,
                    "feishu_code": feishu_code,
                    "code": "feishu_upstream_error",
                }
                transport_error = _local_transport_error(status, payload)
                if transport_error:
                    upstream_err["detail"] = transport_error
                return upstream_err
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            if action == "get_attachment_download_url" and params.get("download_bytes") is True:
                urls = data.get("download_urls") or []
                first_url = ""
                if isinstance(urls, list) and urls:
                    first = urls[0]
                    if isinstance(first, Mapping):
                        first_url = str(first.get("download_url") or "").strip()
                    elif isinstance(first, str):
                        first_url = first.strip()
                if not first_url:
                    return {"ok": False, "status": 404, "code": "attachment_download_url_missing"}
                dl_status, raw_bytes = self._http_bytes(
                    first_url,
                    headers={"User-Agent": "ResearchImageArchive/1.0", "Accept": "*/*"},
                    timeout=30.0,
                )
                if dl_status != 200 or not raw_bytes:
                    return {"ok": False, "status": dl_status or 502, "code": "attachment_download_failed"}
                return {
                    "ok": True,
                    "status": 200,
                    "data": {"content_b64": base64.b64encode(raw_bytes).decode("ascii")},
                }
            return {"ok": True, "status": 200, "data": data}
        return {"ok": False, "status": 401, "code": "token_refresh_failed"}


def call_uds_proxy(
    socket_path: str,
    session_secret: str,
    *,
    action: str,
    mailbox: str = "",
    params: Mapping[str, Any] | None = None,
    timeout: float = 35.0,
) -> dict[str, Any]:
    """Client helper used by child processes to call the parent UDS read-only proxy."""
    req = {
        "session_secret": session_secret,
        "action": action,
        "mailbox": mailbox,
        "params": dict(params) if params is not None else {},
    }
    raw_req = (json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(socket_path)
        sock.sendall(raw_req)
        buf = bytearray()
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf.extend(chunk)
            if b"\n" in chunk:
                break
    finally:
        sock.close()
    raw_line = bytes(buf).split(b"\n", 1)[0]
    parsed = json.loads(raw_line.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise RuntimeError("Invalid proxy response")
    return parsed
