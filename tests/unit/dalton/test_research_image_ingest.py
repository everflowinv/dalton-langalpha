"""Unit tests for research_image_ingest permanent-failure skipping and exhausted job accounting."""

from __future__ import annotations

import base64
import http.client
import io
import json
import sys
import urllib.error
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import numpy as np
import pytest
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[3]
RUNTIME_SCRIPTS_DIR = REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "scripts"

if str(RUNTIME_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(RUNTIME_SCRIPTS_DIR))

import research_image_ingest  # noqa: E402
import research_images  # noqa: E402


def _make_image_bytes(fmt: str = "PNG", size: tuple[int, int] = (200, 120)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=(32, 96, 160)).save(buf, format=fmt)
    return buf.getvalue()


def _make_html_gmail_payload(urls: list[str]) -> dict[str, Any]:
    html = "<html><body>" + "".join(f'<img src="{u}" alt="chart">' for u in urls) + "</body></html>"
    encoded = base64.urlsafe_b64encode(html.encode("utf-8")).decode("ascii")
    return {
        "payload": {
            "mimeType": "text/html",
            "headers": [],
            "body": {"data": encoded},
        }
    }


def _make_store(tmp_path: Path, embed_side_effect: Any = None) -> research_images.ImageStore:
    store = research_images.ImageStore(tmp_path)
    if embed_side_effect is None:
        embed_side_effect = lambda *_args, **_kw: np.ones(research_images.DIMS, dtype=np.float32)  # noqa: E731
    store.embed = create_autospec(store.embed, side_effect=embed_side_effect)
    return store


def test_permanent_failures_skipped_with_safe_reason_and_article_completes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _make_store(tmp_path)
    good_png = _make_image_bytes("PNG")
    unsupported_bmp = _make_image_bytes("BMP")

    url_good = "https://cdn.example.com/chart-ok.png?token=SUPER_SECRET_1"
    url_403 = "https://marquee.gs.com/private-chart.png?token=SUPER_SECRET_2"
    url_404 = "https://substackcdn.com/missing.png?sig=SUPER_SECRET_3"
    url_html = "https://marquee.gs.com/login-redirect?token=SUPER_SECRET_4"
    url_svg = "https://cdn.example.com/vector.svg?token=SUPER_SECRET_5"
    url_bmp = "https://cdn.example.com/legacy.bmp?token=SUPER_SECRET_6"

    def fake_download(url: str) -> bytes:
        if url == url_good:
            return good_png
        if url == url_403:
            raise ValueError("image_http_403")
        if url == url_404:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        if url == url_html:
            raise ValueError("not_an_image_response")
        if url == url_svg:
            return b"<svg xmlns='http://www.w3.org/2000/svg'><rect width='100' height='100'/></svg>"
        if url == url_bmp:
            return unsupported_bmp
        raise AssertionError(f"unexpected url: {url}")

    download_stub = create_autospec(research_image_ingest.download_image, side_effect=fake_download)
    monkeypatch.setattr(research_image_ingest, "download_image", download_stub)

    enq = research_images.enqueue(
        "sales-notes",
        "msg-perm-1",
        "gmail",
        _make_html_gmail_payload([url_good, url_403, url_404, url_html, url_svg, url_bmp]),
        {"title": "Broker Note", "date": "2026-12-07", "original_source": "gs@gs.com"},
        root=tmp_path,
    )
    job_file = tmp_path / "state" / "research-images" / "queue" / f"{enq['job']}.json"

    res = research_image_ingest.process(store, source="sales-notes")
    assert res["ok"] is True
    assert res["status"] == "ok"
    assert res["indexed"] == 1
    assert res["skipped"] == 5
    assert res["errors"] == 0
    assert res["pending_jobs"] == 0
    assert res["exhausted_jobs"] == 0

    saved = json.loads(job_file.read_text(encoding="utf-8"))
    assert "SUPER_SECRET" not in json.dumps(saved["results"])
    assert saved["status"] == "complete"
    assert saved["attempts"] == 1

    by_src = {item["src"]: saved["results"][item["locator"]] for item in saved["items"]}
    assert by_src[url_good]["status"] == "indexed"
    assert by_src[url_403] == {"status": "skipped", "reason": "image_http_403"}
    assert by_src[url_404] == {"status": "skipped", "reason": "image_http_404"}
    assert by_src[url_html] == {"status": "skipped", "reason": "not_an_image_response"}
    assert by_src[url_svg] == {"status": "skipped", "reason": "unsupported_or_invalid_image"}
    assert by_src[url_bmp] == {"status": "skipped", "reason": "unsupported_image_format"}


def test_transient_5xx_timeout_and_gemini_rate_limit_keep_retrying(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    good_png = _make_image_bytes("PNG")
    url_503 = "https://cdn.example.com/flaky-503.png"
    url_timeout = "https://cdn.example.com/slow-timeout.png"
    url_gemini = "https://cdn.example.com/gemini-429.png"

    class _RateLimitError(RuntimeError):
        pass

    embed_calls = 0

    def flaky_embed(*_args: Any, **_kw: Any) -> Any:
        nonlocal embed_calls
        embed_calls += 1
        if embed_calls == 1:
            raise _RateLimitError("429 RESOURCE_EXHAUSTED key=SECRET_KEY")
        return np.ones(research_images.DIMS, dtype=np.float32)

    store = _make_store(tmp_path, embed_side_effect=flaky_embed)

    download_attempts: dict[str, int] = {url_503: 0, url_timeout: 0, url_gemini: 0}

    def flaky_download(url: str) -> bytes:
        download_attempts[url] += 1
        if url == url_503 and download_attempts[url] == 1:
            raise ValueError("image_http_503")
        if url == url_timeout and download_attempts[url] == 1:
            raise TimeoutError("timed out")
        return good_png

    download_stub = create_autospec(research_image_ingest.download_image, side_effect=flaky_download)
    monkeypatch.setattr(research_image_ingest, "download_image", download_stub)

    enq = research_images.enqueue(
        "funda-ai",
        "msg-transient-1",
        "gmail",
        _make_html_gmail_payload([url_503, url_timeout, url_gemini]),
        {"title": "Transient Note", "date": "2026-12-07"},
        root=tmp_path,
    )
    job_file = tmp_path / "state" / "research-images" / "queue" / f"{enq['job']}.json"

    # Attempt 1: 503, TimeoutError, and Gemini rate limit all count as errors and leave job pending
    r1 = research_image_ingest.process(store, source="funda-ai")
    assert r1["ok"] is True
    assert r1["status"] == "partial"
    assert r1["indexed"] == 0
    assert r1["skipped"] == 0
    assert r1["errors"] == 3
    assert r1["pending_jobs"] == 1
    assert r1["exhausted_jobs"] == 0

    raw_after_1 = job_file.read_text(encoding="utf-8")
    assert "SECRET_KEY" not in raw_after_1
    saved1 = json.loads(raw_after_1)
    assert saved1["status"] == "pending"
    assert saved1["attempts"] == 1
    by_src1 = {item["src"]: saved1["results"][item["locator"]] for item in saved1["items"]}
    assert by_src1[url_503] == {"status": "error", "error": "image_http_503"}
    assert by_src1[url_timeout] == {"status": "error", "error": "TimeoutError"}
    assert by_src1[url_gemini] == {"status": "error", "error": "_RateLimitError"}

    # Attempt 2: all transient errors recover and job completes
    r2 = research_image_ingest.process(store, source="funda-ai")
    assert r2["ok"] is True
    assert r2["status"] == "ok"
    assert r2["indexed"] == 3
    assert r2["errors"] == 0
    assert r2["pending_jobs"] == 0
    assert r2["exhausted_jobs"] == 0

    saved2 = json.loads(job_file.read_text(encoding="utf-8"))
    assert saved2["status"] == "complete"
    assert saved2["attempts"] == 2


def test_pending_and_exhausted_jobs_counted_separately_and_status_ignores_exhausted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _make_store(tmp_path)
    url_fail = "https://cdn.example.com/always-502.png"

    def always_502(_url: str) -> bytes:
        raise ValueError("image_http_502")

    download_stub = create_autospec(research_image_ingest.download_image, side_effect=always_502)
    monkeypatch.setattr(research_image_ingest, "download_image", download_stub)

    # Seed one exhausted job (attempts=3) and one actionable job (attempts=0)
    enq_exhausted = research_images.enqueue(
        "tmtb",
        "doc-exhausted",
        "gmail",
        _make_html_gmail_payload([url_fail]),
        {"title": "Exhausted Doc", "date": "2026-12-06"},
        root=tmp_path,
    )
    exhausted_file = tmp_path / "state" / "research-images" / "queue" / f"{enq_exhausted['job']}.json"
    exhausted_doc = json.loads(exhausted_file.read_text(encoding="utf-8"))
    exhausted_doc["status"] = "pending"
    exhausted_doc["attempts"] = 3
    exhausted_file.write_text(json.dumps(exhausted_doc), encoding="utf-8")

    research_images.enqueue(
        "tmtb",
        "doc-active",
        "gmail",
        _make_html_gmail_payload([url_fail]),
        {"title": "Active Doc", "date": "2026-12-07"},
        root=tmp_path,
    )

    # Attempt 1 on active doc: 1 actionable pending job, 1 exhausted job -> status='partial'
    r1 = research_image_ingest.process(store, source="tmtb")
    assert r1["status"] == "partial"
    assert r1["pending_jobs"] == 1
    assert r1["exhausted_jobs"] == 1

    cov1 = store.queue_coverage("tmtb")
    assert cov1["tracked_jobs"] == 2
    assert cov1["complete_jobs"] == 0
    assert cov1["pending_jobs"] == 1
    assert cov1["exhausted_jobs"] == 1

    # Attempt 2 on active doc: still attempts=2 (< 3) -> still pending_jobs=1, status='partial'
    r2 = research_image_ingest.process(store, source="tmtb")
    assert r2["status"] == "partial"
    assert r2["pending_jobs"] == 1
    assert r2["exhausted_jobs"] == 1

    # Attempt 3 on active doc: reaches attempts=3 -> both jobs are now exhausted, pending_jobs=0, status='ok'
    r3 = research_image_ingest.process(store, source="tmtb")
    assert r3["ok"] is True
    assert r3["status"] == "ok"
    assert r3["pending_jobs"] == 0
    assert r3["exhausted_jobs"] == 2

    cov3 = store.queue_coverage("tmtb")
    assert cov3["tracked_jobs"] == 2
    assert cov3["complete_jobs"] == 0
    assert cov3["pending_jobs"] == 0
    assert cov3["exhausted_jobs"] == 2

    # Subsequent drain with only exhausted jobs: does nothing, reports status='ok', pending_jobs=0, exhausted_jobs=2
    r4 = research_image_ingest.process(store, source="tmtb")
    assert r4["ok"] is True
    assert r4["status"] == "ok"
    assert r4["jobs"] == []
    assert r4["pending_jobs"] == 0
    assert r4["exhausted_jobs"] == 2


def test_short_read_and_truncated_stream_are_retried_not_skipped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    good_png = _make_image_bytes("PNG")

    # 1. download_image turns Content-Length short reads and empty premature EOF into IncompleteRead
    class _FakeResp:
        def __init__(self, status: int, headers: dict[str, str], chunks: list[bytes | Exception], length: int | None = None):
            self.status = status
            self._headers = {k.lower(): v for k, v in headers.items()}
            self._chunks = list(chunks)
            self.length = length
            self.chunked = False

        def getheader(self, name: str, default: str = "") -> str:
            return self._headers.get(name.lower(), default)

        def read(self, _amt: int = 65536) -> bytes:
            if not self._chunks:
                return b""
            nxt = self._chunks.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

    next_resp: list[_FakeResp] = []

    class _FakeConn:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            pass

        def request(self, *_a: Any, **_kw: Any) -> None:
            pass

        def getresponse(self) -> _FakeResp:
            return next_resp.pop(0)

        def close(self) -> None:
            pass

    monkeypatch.setattr(research_image_ingest, "PinnedHTTPS", _FakeConn)

    # Short read vs Content-Length -> IncompleteRead (retryable)
    next_resp.append(_FakeResp(200, {"Content-Type": "image/png", "Content-Length": str(len(good_png))}, [good_png[:24]]))
    with pytest.raises(http.client.IncompleteRead):
        research_image_ingest.download_image("https://cdn.example.com/truncated.png")

    # Short read with non-image Content-Type STILL checks completeness FIRST -> IncompleteRead (retryable), NOT not_an_image_response!
    next_resp.append(_FakeResp(200, {"Content-Type": "text/html", "Content-Length": "5000"}, [b"<html>partial"]))
    with pytest.raises(http.client.IncompleteRead):
        research_image_ingest.download_image("https://cdn.example.com/truncated-html.png")

    # Complete non-image response (length == Content-Length) -> not_an_image_response (permanent skip)
    full_html = b"<html><body>login</body></html>"
    next_resp.append(_FakeResp(200, {"Content-Type": "text/html", "Content-Length": str(len(full_html))}, [full_html]))
    with pytest.raises(ValueError, match="^not_an_image_response$"):
        research_image_ingest.download_image("https://cdn.example.com/complete-html.png")

    # Premature close with 0 bytes and no Content-Length -> IncompleteRead (retryable)
    next_resp.append(_FakeResp(200, {"Content-Type": "image/png"}, []))
    with pytest.raises(http.client.IncompleteRead):
        research_image_ingest.download_image("https://cdn.example.com/empty-eof.png")

    # Mid-stream RemoteDisconnected -> propagates (retryable)
    next_resp.append(_FakeResp(200, {"Content-Type": "image/png"}, [http.client.RemoteDisconnected("closed")]))
    with pytest.raises(http.client.RemoteDisconnected):
        research_image_ingest.download_image("https://cdn.example.com/reset.png")

    # 2. End-to-end process(): short read retries and recovers, whereas complete non-image body skips
    store = _make_store(tmp_path)
    url_short = "https://cdn.example.com/short-then-ok.png"
    url_reset = "https://cdn.example.com/reset-then-ok.png"
    url_complete_html = "https://cdn.example.com/full-not-image.bin"

    calls: dict[str, int] = {url_short: 0, url_reset: 0, url_complete_html: 0}

    def scripted_download(url: str) -> bytes:
        calls[url] += 1
        if url == url_short and calls[url] == 1:
            raise http.client.IncompleteRead(good_png[:20], len(good_png) - 20)
        if url == url_reset and calls[url] == 1:
            raise http.client.RemoteDisconnected("peer closed early")
        if url == url_complete_html:
            return b"<html><body>not an image</body></html>"
        return good_png

    monkeypatch.setattr(
        research_image_ingest,
        "download_image",
        create_autospec(research_image_ingest.download_image, side_effect=scripted_download),
    )

    enq = research_images.enqueue(
        "sales-notes",
        "msg-short-read-1",
        "gmail",
        _make_html_gmail_payload([url_short, url_reset, url_complete_html]),
        {"title": "Short Read Test", "date": "2026-12-07"},
        root=tmp_path,
    )
    job_file = tmp_path / "state" / "research-images" / "queue" / f"{enq['job']}.json"

    r1 = research_image_ingest.process(store, source="sales-notes")
    assert r1["status"] == "partial"
    assert r1["skipped"] == 1
    assert r1["errors"] == 2
    assert r1["pending_jobs"] == 1
    saved1 = json.loads(job_file.read_text(encoding="utf-8"))
    by_src1 = {item["src"]: saved1["results"][item["locator"]] for item in saved1["items"]}
    assert by_src1[url_short] == {"status": "error", "error": "IncompleteRead"}
    assert by_src1[url_reset] == {"status": "error", "error": "RemoteDisconnected"}
    assert by_src1[url_complete_html] == {"status": "skipped", "reason": "unsupported_or_invalid_image"}

    # Attempt 2 recovers the two transient short-read items and completes the article
    r2 = research_image_ingest.process(store, source="sales-notes")
    assert r2["status"] == "ok"
    assert r2["indexed"] == 2
    assert r2["errors"] == 0
    assert r2["pending_jobs"] == 0
    saved2 = json.loads(job_file.read_text(encoding="utf-8"))
    assert saved2["status"] == "complete"


def test_feishu_attachment_missing_skipped_while_auth_and_rate_limit_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    good_png = _make_image_bytes("PNG")
    good_b64 = base64.b64encode(good_png).decode("ascii")

    attempt_counts: dict[str, int] = {}

    class _FakeUnixSocket:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            self._resp_bytes = b""
            self._sent = False

        def settimeout(self, _timeout: float) -> None:
            pass

        def connect(self, _path: str) -> None:
            pass

        def sendall(self, data: bytes) -> None:
            req = json.loads(data.split(b"\n", 1)[0].decode("utf-8"))
            att_id = (req.get("params") or {}).get("attachment_ids", [""])[0]
            attempt_counts[att_id] = attempt_counts.get(att_id, 0) + 1
            if att_id == "att_ok":
                resp = {"ok": True, "status": 200, "data": {"content_b64": good_b64}}
            elif att_id == "att_missing_url":
                resp = {"ok": False, "status": 404, "code": "attachment_download_url_missing", "detail": "token=SECRET_A"}
            elif att_id == "att_dl_404":
                resp = {"ok": False, "status": 404, "code": "attachment_download_failed"}
            elif att_id == "att_upstream_404":
                resp = {"ok": False, "status": 404, "feishu_code": 999, "code": "feishu_upstream_error"}
            elif att_id == "att_auth_401":
                if attempt_counts[att_id] == 1:
                    resp = {"ok": False, "status": 401, "code": "token_refresh_failed", "detail": "Bearer SECRET_B"}
                else:
                    resp = {"ok": True, "status": 200, "data": {"content_b64": good_b64}}
            elif att_id == "att_rate_429":
                if attempt_counts[att_id] == 1:
                    resp = {"ok": False, "status": 429, "code": "feishu_upstream_error"}
                else:
                    resp = {"ok": True, "status": 200, "data": {"content_b64": good_b64}}
            else:
                resp = {"ok": False, "status": 500, "code": "unexpected_secret_code"}
            self._resp_bytes = (json.dumps(resp) + "\n").encode("utf-8")

        def recv(self, _size: int) -> bytes:
            if self._sent:
                return b""
            self._sent = True
            return self._resp_bytes

        def close(self) -> None:
            pass

    monkeypatch.setattr(research_image_ingest.socket, "socket", _FakeUnixSocket)

    store = _make_store(tmp_path)
    proxy_ctx = {"uds_socket_path": "/tmp/fake-feishu.sock", "session_secret": "test-secret"}

    # Job 1: 1 valid + 3 explicit missing attachments -> all missing skipped, job completes
    enq1 = research_images.enqueue(
        "sales-notes",
        "feishu:msg-missing-1",
        "feishu",
        {
            "mailbox_key": "public",
            "feishu_message_id": "msg-missing-1",
            "mime_payload": {},
            "attachments": [
                {"id": "att_ok", "filename": "ok.png", "mime_type": "image/png"},
                {"id": "att_missing_url", "filename": "m1.png", "mime_type": "image/png"},
                {"id": "att_dl_404", "filename": "m2.png", "mime_type": "image/png"},
                {"id": "att_upstream_404", "filename": "m3.png", "mime_type": "image/png"},
            ],
        },
        {"title": "Feishu Missing", "date": "2026-12-07"},
        root=tmp_path,
    )
    job1_file = tmp_path / "state" / "research-images" / "queue" / f"{enq1['job']}.json"

    r1 = research_image_ingest.process(store, source="sales-notes", proxy_ctx=proxy_ctx)
    assert r1["status"] == "ok"
    assert r1["indexed"] == 1
    assert r1["skipped"] == 3
    assert r1["errors"] == 0
    raw1 = job1_file.read_text(encoding="utf-8")
    assert "SECRET_A" not in raw1
    saved1 = json.loads(raw1)
    assert saved1["status"] == "complete"
    assert saved1["results"]["feishu_att:att_missing_url"] == {
        "status": "skipped",
        "reason": "feishu_attachment_download_url_missing_404",
    }
    assert saved1["results"]["feishu_att:att_dl_404"] == {
        "status": "skipped",
        "reason": "feishu_attachment_download_failed_404",
    }
    assert saved1["results"]["feishu_att:att_upstream_404"] == {
        "status": "skipped",
        "reason": "feishu_upstream_error_404",
    }

    # Job 2: 401 auth failure and 429 rate limit stay retryable errors with safe labels
    enq2 = research_images.enqueue(
        "sales-notes",
        "feishu:msg-transient-2",
        "feishu",
        {
            "mailbox_key": "public",
            "feishu_message_id": "msg-transient-2",
            "mime_payload": {},
            "attachments": [
                {"id": "att_auth_401", "filename": "a1.png", "mime_type": "image/png"},
                {"id": "att_rate_429", "filename": "a2.png", "mime_type": "image/png"},
            ],
        },
        {"title": "Feishu Transient", "date": "2026-12-07"},
        root=tmp_path,
    )
    job2_file = tmp_path / "state" / "research-images" / "queue" / f"{enq2['job']}.json"

    r2 = research_image_ingest.process(store, source="sales-notes", proxy_ctx=proxy_ctx)
    assert r2["status"] == "partial"
    assert r2["skipped"] == 0
    assert r2["errors"] == 2
    assert r2["pending_jobs"] == 1
    raw2 = job2_file.read_text(encoding="utf-8")
    assert "SECRET_B" not in raw2
    saved2 = json.loads(raw2)
    assert saved2["status"] == "pending"
    assert saved2["results"]["feishu_att:att_auth_401"] == {
        "status": "error",
        "error": "feishu_token_refresh_failed_401",
    }
    assert saved2["results"]["feishu_att:att_rate_429"] == {
        "status": "error",
        "error": "feishu_upstream_error_429",
    }

    # Attempt 2 recovers both
    r3 = research_image_ingest.process(store, source="sales-notes", proxy_ctx=proxy_ctx)
    assert r3["status"] == "ok"
    assert r3["indexed"] == 2
    assert r3["pending_jobs"] == 0
    assert json.loads(job2_file.read_text(encoding="utf-8"))["status"] == "complete"


def test_direct_wechat_mp_process_enforces_shared_daily_ledger_and_reserves_legacy_slots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    good_png = _make_image_bytes("PNG")
    store = _make_store(tmp_path)
    monkeypatch.setattr(
        research_images,
        "allowed_sources",
        lambda *_a, **_kw: ("company-wiki", "sales-notes", "tmtb", "funda-ai", "wechat-mp"),
    )

    # Pre-seed shared daily ledger with 8/10 image_discover reads used on 2026-12-07
    for _ in range(8):
        assert research_image_ingest._wechat_mp_try_consume_discovery(tmp_path, "2026-12-07") is True

    # Enqueue 4 legacy jobs (no items) and 2 pre-discovered jobs (with items)
    for idx in range(4):
        research_images.enqueue(
            "wechat-mp",
            f"alphaengine:legacy_{idx}",
            "tmtb",
            {"doc_id": f"legacy_{idx}"},
            {"title": f"Legacy {idx}", "date": "2026-12-01"},
            root=tmp_path,
        )
    for idx in range(2):
        url = f"https://mmbiz.qpic.cn/predisc_{idx}.png"
        research_images.enqueue(
            "wechat-mp",
            f"alphaengine:predisc_{idx}",
            "tmtb",
            {"doc_id": f"predisc_{idx}"},
            {"title": f"PreDisc {idx}", "date": "2026-12-07"},
            root=tmp_path,
            items=[{"kind": "url", "src": url, "name": "", "locator": f"html:{research_images.sha(url.encode())}"}],
        )

    execution_order: list[str] = []

    def fake_discover(job: dict[str, Any], _store: Any) -> list[dict[str, Any]]:
        execution_order.append(f"discover:{job['doc_key']}")
        return []

    def fake_download(url: str) -> bytes:
        execution_order.append(f"download:{url}")
        return good_png

    monkeypatch.setattr(
        research_image_ingest,
        "discover",
        create_autospec(research_image_ingest.discover, side_effect=fake_discover),
    )
    monkeypatch.setattr(
        research_image_ingest,
        "download_image",
        create_autospec(research_image_ingest.download_image, side_effect=fake_download),
    )

    # Direct process() run (same path as research_images.sh process --source wechat-mp):
    # remaining cap is 10 - 8 = 2 -> runs 2 legacy jobs FIRST, then 2 pre-discovered jobs, skips remaining 2 legacy jobs.
    r1 = research_image_ingest.process(store, source="wechat-mp", usage_date="2026-12-07")
    assert r1["ok"] is True
    assert r1["discovery_reads"] == 2
    assert r1["indexed"] == 2
    assert r1["pending_jobs"] == 2
    assert execution_order[:2] == [
        execution_order[0],
        execution_order[1],
    ]
    assert all(step.startswith("discover:") for step in execution_order[:2])
    assert all(step.startswith("download:") for step in execution_order[2:])
    assert research_image_ingest._wechat_mp_daily_usage_read(tmp_path, "2026-12-07") == 10

    # Second direct run on the same day sees 10/10 used -> 0 discoveries
    execution_order.clear()
    r2 = research_image_ingest.process(store, source="wechat-mp", usage_date="2026-12-07")
    assert r2["discovery_reads"] == 0
    assert r2["jobs"] == []
    assert execution_order == []
    assert r2["pending_jobs"] == 2


def test_wechat_mp_discovery_charges_before_request_even_on_error_and_stops_at_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _make_store(tmp_path)
    monkeypatch.setattr(
        research_images,
        "allowed_sources",
        lambda *_a, **_kw: ("company-wiki", "sales-notes", "tmtb", "funda-ai", "wechat-mp"),
    )
    # Seed 8/10 used -> 2 slots left
    for _ in range(8):
        assert research_image_ingest._wechat_mp_try_consume_discovery(tmp_path, "2026-12-07") is True

    for idx in range(3):
        research_images.enqueue(
            "wechat-mp",
            f"alphaengine:err_cap_{idx}",
            "tmtb",
            {"doc_id": f"err_cap_{idx}"},
            {"title": f"Doc {idx}", "date": "2026-12-07"},
            root=tmp_path,
        )

    seen_in_discover: list[tuple[str, int]] = []

    def flaky_discover(job: dict[str, Any], _store: Any) -> list[dict[str, Any]]:
        used_now = research_image_ingest._wechat_mp_daily_usage_read(tmp_path, "2026-12-07")
        seen_in_discover.append((job["doc_key"], used_now))
        if len(seen_in_discover) == 1:
            raise RuntimeError("alphaengine_source_unavailable")
        return []

    discover_stub = create_autospec(research_image_ingest.discover, side_effect=flaky_discover)
    monkeypatch.setattr(research_image_ingest, "discover", discover_stub)

    res = research_image_ingest.process(store, source="wechat-mp", usage_date="2026-12-07")
    # 1st job charged 8->9 BEFORE discover() raised; 2nd job charged 9->10; 3rd job never called discover()!
    assert discover_stub.call_count == 2
    assert [u for _, u in seen_in_discover] == [9, 10]
    assert res["discovery_reads"] == 2
    assert research_image_ingest._wechat_mp_daily_usage_read(tmp_path, "2026-12-07") == 10

    # Once ledger is at cap (10/10), another run must NOT call discover() at all
    res2 = research_image_ingest.process(store, source="wechat-mp", usage_date="2026-12-07")
    assert discover_stub.call_count == 2
    assert res2["discovery_reads"] == 0


def test_feishu_uds_proxy_rejects_short_read_as_transient_not_200(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib.util

    proxy_path = REPO_ROOT / "scripts" / "dalton" / "feishu_mail_uds_proxy.py"
    spec = importlib.util.spec_from_file_location("test_feishu_uds_proxy_mod", proxy_path)
    assert spec is not None and spec.loader is not None
    proxy_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(proxy_mod)

    class _ShortUrlResp:
        status = 200
        headers = {"Content-Length": "500"}
        length = 468
        chunked = False

        def __init__(self) -> None:
            self._chunks = [b"\x89PNG" + b"x" * 28]

        def __enter__(self) -> "_ShortUrlResp":
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def read(self, _amt: int = 65536) -> bytes:
            return self._chunks.pop(0) if self._chunks else b""

    monkeypatch.setattr(
        proxy_mod.urllib.request,
        "urlopen",
        create_autospec(proxy_mod.urllib.request.urlopen, side_effect=lambda *_a, **_kw: _ShortUrlResp()),
    )

    # 1. _default_http_bytes returns transient 502 (not 200) on truncated body
    dl_status, raw_bytes = proxy_mod._default_http_bytes(
        "https://feishu.example.test/att.png",
        headers={"User-Agent": "test"},
    )
    assert dl_status == 502
    assert raw_bytes == b""

    # 2. Proxy handle_request returns ok=False, status=502 (transient attachment_download_failed), never 200
    proxy = proxy_mod.FeishuMailReadOnlyUdsProxy(
        {
            "mode": "public_only",
            "public_mailbox": {"mailbox_id": "pub@example.com", "tenant_access_token": "tok"},
        },
        http_json_fn=lambda *_a, **_kw: (
            200,
            {"code": 0, "data": {"download_urls": [{"download_url": "https://feishu.example.test/att.png"}]}},
        ),
        http_bytes_fn=proxy_mod._default_http_bytes,
        sleep_fn=lambda _s: None,
    )
    resp = proxy.handle_request(
        {
            "session_secret": proxy.session_secret,
            "action": "get_attachment_download_url",
            "mailbox": "public",
            "params": {"message_id": "m1", "attachment_ids": ["a1"], "download_bytes": True},
        }
    )
    assert resp["ok"] is False
    assert resp["status"] == 502
    assert resp["code"] == "attachment_download_failed"


def test_non_wechat_source_keeps_original_mtime_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    good_png = _make_image_bytes("PNG")
    store = _make_store(tmp_path)

    # Job A (tmtb, older mtime) ALREADY has 'items' (e.g. partial prior run)
    url_a = "https://cdn.example.com/tmtb-a.png"
    enq_a = research_images.enqueue(
        "tmtb",
        "alphaengine:tmtb_older_with_items",
        "tmtb",
        {"doc_id": "tmtb_older_with_items"},
        {"title": "Older TMTB", "date": "2026-12-06"},
        root=tmp_path,
        items=[{"kind": "url", "src": url_a, "name": "", "locator": f"html:{research_images.sha(url_a.encode())}"}],
    )
    # Job B (tmtb, newer mtime) does NOT have 'items' yet
    enq_b = research_images.enqueue(
        "tmtb",
        "alphaengine:tmtb_newer_undiscovered",
        "tmtb",
        {"doc_id": "tmtb_newer_undiscovered"},
        {"title": "Newer TMTB", "date": "2026-12-07"},
        root=tmp_path,
    )
    qdir = tmp_path / "state" / "research-images" / "queue"
    os.utime(qdir / f"{enq_a['job']}.json", (1_700_000_000, 1_700_000_000))
    os.utime(qdir / f"{enq_b['job']}.json", (1_700_000_100, 1_700_000_100))

    discover_stub = create_autospec(research_image_ingest.discover, return_value=[])
    download_stub = create_autospec(research_image_ingest.download_image, return_value=good_png)
    monkeypatch.setattr(research_image_ingest, "discover", discover_stub)
    monkeypatch.setattr(research_image_ingest, "download_image", download_stub)

    # With max_jobs=1, non-wechat source 'tmtb' must follow original mtime order: older Job A FIRST!
    res = research_image_ingest.process(store, source="tmtb", max_jobs=1)
    assert res["ok"] is True
    assert [j["doc_key"] for j in res["jobs"]] == ["alphaengine:tmtb_older_with_items"]
    assert discover_stub.call_count == 0
    assert download_stub.call_count == 1
