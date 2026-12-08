"""Unit tests for wiki post-ingest hooks, Everflow image queueing, and historical backfill."""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import io
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import numpy as np
from PIL import Image
import pytest

from src.dalton.capabilities import CapabilityId
from src.dalton.profile import DeploymentProfile
from src.dalton.research_host.app import ResearchHostConfig, ResearchHostRuntime
from src.dalton.research_host.connector_registry import ConnectorRegistry
from src.dalton.research_host.wiki_store import OpenWikiStore

REPO_ROOT = Path(__file__).resolve().parents[3]
RUNTIME_ROOT = REPO_ROOT / "scripts" / "dalton" / "research_runtime"
RUNTIME_SCRIPTS_DIR = RUNTIME_ROOT / "scripts"
BACKFILL_SCRIPT_PATH = REPO_ROOT / "scripts" / "dalton" / "ops" / "prod" / "backfill_wiki_images.py"

for _p in (str(RUNTIME_ROOT), str(RUNTIME_SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import host_connectors  # noqa: E402
from host_connectors import wiki_images  # noqa: E402
import research_images  # noqa: E402


def _load_backfill_module() -> Any:
    spec = importlib.util.spec_from_file_location("dalton_backfill_wiki_images_test", BACKFILL_SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_minimal_pdf(text: str = "NVIDIA Q3 revenue grew 94 percent") -> bytes:
    return (
        f"%PDF-1.4\n1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
        f"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n"
        f"3 0 obj << /Type /Page /Parent 2 0 R /Contents 4 0 R >> endobj\n"
        f"4 0 obj << >> stream\nBT ({text}) Tj ET\nendstream endobj\n%%EOF\n"
    ).encode("latin-1")


def _make_minimal_docx(text: str = "AI infrastructure demand outlook") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>",
        )
    return buf.getvalue()


def _make_minimal_png(
    color: tuple[int, int, int] = (10, 40, 120),
    size: tuple[int, int] = (200, 120),
) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="PNG")
    return buf.getvalue()


def _file_payload(filename: str, data: bytes) -> dict[str, str]:
    return {
        "filename": filename,
        "content_b64": base64.b64encode(data).decode("ascii"),
    }


def _make_store_without_cli(tmp_path: Path, registry: ConnectorRegistry) -> OpenWikiStore:
    store = OpenWikiStore(tmp_path, post_ingest_hooks=registry.wiki_post_ingest_hooks)
    store._cli_checked = True
    store._cli_module = None
    return store


# ---------------------------------------------------------------------------
# 1. Public framework: ConnectorRegistry + OpenWikiStore post-ingest hook
# ---------------------------------------------------------------------------


def test_wiki_post_ingest_hook_called_once_on_pdf_and_docx_in_order(tmp_path: Path) -> None:
    registry = ConnectorRegistry()
    store = _make_store_without_cli(tmp_path, registry)

    captured: list[dict[str, Any]] = []
    call_order: list[str] = []

    def hook_one(info: dict[str, Any]) -> None:
        call_order.append("first")
        captured.append({**info, "tags": list(info["tags"])})
        info["tags"].append("mutated-by-first")

    def hook_two(info: dict[str, Any]) -> None:
        call_order.append("second")
        assert "mutated-by-first" not in info["tags"]

    registry.register_wiki_post_ingest(hook_one)
    registry.register_wiki_post_ingest(hook_two)

    pdf_bytes = _make_minimal_pdf("NVIDIA FY26 datacenter outlook")
    status, receipt = asyncio.run(
        store.ingest(
            {
                "target_type": "company",
                "target": "NVDA",
                "content_type": "research-report",
                "date": "2026-12-01",
                "source": "broker-pdf",
                "file": _file_payload("nvda-q3.pdf", pdf_bytes),
            }
        )
    )

    assert status == 200
    assert receipt["ok"] is True
    assert receipt["status"] == "ingested"
    assert call_order == ["first", "second"]
    assert len(captured) == 1

    info = captured[0]
    expected_orig = (tmp_path / receipt["original_filepath"]).resolve()
    assert expected_orig.is_file()
    assert info == {
        "doc_id": receipt["doc_id"],
        "original_path": str(expected_orig),
        "original_suffix": ".pdf",
        "title": "nvda-q3.md",
        "date": "2026-12-01",
        "target_type": "company",
        "target": "NVDA",
        "source": "broker-pdf",
        "tags": ["research-report"],
    }

    docx_bytes = _make_minimal_docx("Semiconductor capex survey")
    status2, receipt2 = asyncio.run(
        store.ingest(
            {
                "target_type": "sector",
                "target": "us-semiconductor",
                "content_type": "channel-check",
                "date": "2026-12-02",
                "file": _file_payload("semi-survey.docx", docx_bytes),
            }
        )
    )
    assert status2 == 200
    assert receipt2["status"] == "ingested"
    assert len(captured) == 2
    assert captured[1]["original_suffix"] == ".docx"
    assert captured[1]["target_type"] == "sector"
    assert captured[1]["target"] == "us-semiconductor"
    assert captured[1]["source"] == "company-wiki"


def test_wiki_post_ingest_hook_skipped_on_single_image_failure_and_duplicate(tmp_path: Path) -> None:
    registry = ConnectorRegistry()
    store = _make_store_without_cli(tmp_path, registry)

    calls: list[dict[str, Any]] = []
    registry.register_wiki_post_ingest(calls.append)

    # Single image ingest -> not called
    img_status, img_receipt = asyncio.run(
        store.ingest(
            {
                "target_type": "company",
                "target": "NVDA",
                "content_type": "chart",
                "date": "2026-12-01",
                "file": _file_payload("chart.png", _make_minimal_png()),
            }
        )
    )
    assert img_status == 200
    assert img_receipt["status"] == "ingested"
    assert img_receipt.get("image_id")
    assert calls == []

    # Plain text / markdown ingest (no binary original) -> not called
    md_status, md_receipt = asyncio.run(
        store.ingest(
            {
                "target_type": "company",
                "target": "NVDA",
                "content_type": "note",
                "date": "2026-12-01",
                "content": "Quick meeting takeaway on datacenter demand.",
            }
        )
    )
    assert md_status == 200
    assert md_receipt["status"] == "ingested"
    assert calls == []

    # Failed ingest (invalid PDF header) -> not called
    bad_status, bad_receipt = asyncio.run(
        store.ingest(
            {
                "target_type": "company",
                "target": "NVDA",
                "content_type": "report",
                "date": "2026-12-01",
                "file": _file_payload("corrupt.pdf", b"not-a-pdf"),
            }
        )
    )
    assert bad_status == 400
    assert bad_receipt["ok"] is False
    assert calls == []

    # Dry-run PDF -> not called
    pdf_bytes = _make_minimal_pdf("Deduplication check content")
    dry_status, dry_receipt = asyncio.run(
        store.ingest(
            {
                "target_type": "company",
                "target": "NVDA",
                "content_type": "report",
                "date": "2026-12-01",
                "dry_run": True,
                "file": _file_payload("dedup.pdf", pdf_bytes),
            }
        )
    )
    assert dry_status == 200
    assert dry_receipt["status"] == "preview"
    assert calls == []

    # First real ingest -> called once
    first_status, first_receipt = asyncio.run(
        store.ingest(
            {
                "target_type": "company",
                "target": "NVDA",
                "content_type": "report",
                "date": "2026-12-01",
                "request_id": "req-dup-1",
                "file": _file_payload("dedup.pdf", pdf_bytes),
            }
        )
    )
    assert first_status == 200
    assert first_receipt["status"] == "ingested"
    assert len(calls) == 1

    # Duplicate content (new request_id / no request_id) -> not called again
    dup_status, dup_receipt = asyncio.run(
        store.ingest(
            {
                "target_type": "company",
                "target": "NVDA",
                "content_type": "report",
                "date": "2026-12-01",
                "request_id": "req-dup-2",
                "file": _file_payload("dedup-copy.pdf", pdf_bytes),
            }
        )
    )
    assert dup_status == 200
    assert dup_receipt["status"] == "duplicate"
    assert len(calls) == 1

    # Idempotent replay (same request_id) -> not called again
    replay_status, replay_receipt = asyncio.run(
        store.ingest(
            {
                "target_type": "company",
                "target": "NVDA",
                "content_type": "report",
                "date": "2026-12-01",
                "request_id": "req-dup-1",
                "file": _file_payload("dedup.pdf", pdf_bytes),
            }
        )
    )
    assert replay_status == 200
    assert replay_receipt.get("idempotent_replay") is True
    assert len(calls) == 1


def test_wiki_post_ingest_hook_exception_does_not_fail_ingest(tmp_path: Path) -> None:
    registry = ConnectorRegistry()
    store = _make_store_without_cli(tmp_path, registry)
    after_calls: list[str] = []

    def exploding_hook(_info: dict[str, Any]) -> None:
        raise RuntimeError("post-ingest failure must be swallowed")

    def healthy_hook(info: dict[str, Any]) -> None:
        after_calls.append(info["doc_id"])

    registry.register_wiki_post_ingest(exploding_hook)
    registry.register_wiki_post_ingest(healthy_hook)

    status, receipt = asyncio.run(
        store.ingest(
            {
                "target_type": "company",
                "target": "AAPL",
                "content_type": "report",
                "date": "2026-12-03",
                "file": _file_payload("aapl-note.pdf", _make_minimal_pdf("Apple services margin")),
            }
        )
    )
    assert status == 200
    assert receipt["ok"] is True
    assert receipt["status"] == "ingested"
    assert after_calls == [receipt["doc_id"]]


def test_worker_creates_image_schema_then_host_ingests_single_image(tmp_path: Path) -> None:
    worker_store = research_images.ImageStore(tmp_path)
    with worker_store.connect(write=True) as conn:
        conn.commit()

    host_store = OpenWikiStore(tmp_path)
    host_store._cli_checked = True
    host_store._cli_module = None
    png_bytes = _make_minimal_png(color=(20, 80, 140), size=(200, 120))

    status, receipt = asyncio.run(
        host_store.ingest(
            {
                "target_type": "company",
                "target": "NVDA",
                "content_type": "chart",
                "date": "2026-12-05",
                "file": _file_payload("gpu-share.png", png_bytes),
            }
        )
    )
    assert status == 200
    assert receipt["ok"] is True
    assert receipt["status"] == "ingested"
    image_id = receipt["image_id"]
    assert image_id.startswith("image:")

    with sqlite3.connect(host_store.images_db) as conn:
        conn.row_factory = sqlite3.Row
        asset = conn.execute("SELECT * FROM assets").fetchone()
        ref = conn.execute("SELECT * FROM refs").fetchone()
    assert asset is not None
    assert asset["mime"] == "image/png"
    assert asset["width"] == 200
    assert asset["height"] == 120
    assert asset["bytes"] == len(png_bytes)
    assert ref is not None
    assert ref["source"] == "company-wiki"
    assert ref["doc_key"] == receipt["doc_id"]
    assert ref["locator"] == "original"

    read_status, read_payload = host_store.read_image(image_id)
    assert read_status == 200
    assert read_payload["document"]["document_id"] == image_id

    worker_read = worker_store.read(image_id)
    assert worker_read["ok"] is True
    assert worker_read["document"]["document_id"] == image_id

    # Re-registering same (source, doc_key) updates in place via ON CONFLICT(source, doc_key, locator)
    updated_id = host_store.register_image_asset(
        image_bytes=png_bytes,
        suffix=".png",
        source="company-wiki",
        doc_key=receipt["doc_id"],
        title="gpu-share-updated.png",
        doc_date="2026-12-05",
        metadata={"parent_document_id": receipt["doc_id"], "company": "NVDA"},
        created_at="2026-12-05T12:00:00+00:00",
    )
    assert updated_id == image_id
    with sqlite3.connect(host_store.images_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM refs").fetchone()[0] == 1
        assert conn.execute("SELECT title FROM refs WHERE id = 1").fetchone()[0] == "gpu-share-updated.png"


def test_host_creates_image_schema_then_worker_writes_pdf_image(tmp_path: Path) -> None:
    host_store = OpenWikiStore(tmp_path)
    host_store._cli_checked = True
    host_store._cli_module = None
    single_png = _make_minimal_png(color=(30, 90, 150), size=(200, 120))

    status, receipt = asyncio.run(
        host_store.ingest(
            {
                "target_type": "company",
                "target": "AAPL",
                "content_type": "chart",
                "date": "2026-12-05",
                "file": _file_payload("iphone-mix.png", single_png),
            }
        )
    )
    assert status == 200
    assert receipt["image_id"] == "image:1"

    with sqlite3.connect(host_store.images_db) as conn:
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(refs)").fetchall()}
    assert "refs_source_date" in indexes

    worker_store = research_images.ImageStore(tmp_path)
    worker_store.embed = create_autospec(
        worker_store.embed,
        side_effect=lambda *_a, **_kw: np.ones(research_images.DIMS, dtype=np.float32),
    )
    pdf_chart_png = _make_minimal_png(color=(180, 60, 40), size=(240, 160))
    added = worker_store.add(
        pdf_chart_png,
        "company-wiki",
        "wiki:99",
        "page:1:xref:7",
        {
            "title": "aapl-q4.md",
            "date": "2026-12-05",
            "parent_document_id": "wiki:99",
            "company": "AAPL",
            "tags": ["report"],
        },
    )
    assert added["status"] == "indexed"
    assert added["document_id"] == "image:2"

    with sqlite3.connect(host_store.images_db) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT r.id, r.source, r.doc_key, r.locator, a.mime, a.width, a.height, a.bytes "
            "FROM refs r JOIN assets a ON a.sha = r.asset_sha ORDER BY r.id"
        ).fetchall()
    assert len(rows) == 2
    assert dict(rows[0]) == {
        "id": 1,
        "source": "company-wiki",
        "doc_key": receipt["doc_id"],
        "locator": "original",
        "mime": "image/png",
        "width": 200,
        "height": 120,
        "bytes": len(single_png),
    }
    assert dict(rows[1]) == {
        "id": 2,
        "source": "company-wiki",
        "doc_key": "wiki:99",
        "locator": "page:1:xref:7",
        "mime": "image/png",
        "width": 240,
        "height": 160,
        "bytes": len(pdf_chart_png),
    }


def test_host_single_image_write_compatible_with_legacy_size_bytes_schema(tmp_path: Path) -> None:
    host_store = OpenWikiStore(tmp_path)
    host_store._cli_checked = True
    host_store._cli_module = None
    host_store.images_dir.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(host_store.images_db) as conn:
        conn.executescript(
            """
            CREATE TABLE assets (
                sha TEXT PRIMARY KEY,
                path TEXT NOT NULL,
                preview_path TEXT NOT NULL,
                width INTEGER,
                height INTEGER,
                mime TEXT NOT NULL,
                size_bytes INTEGER,
                created_at TEXT NOT NULL
            );
            CREATE TABLE refs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                asset_sha TEXT NOT NULL,
                source TEXT NOT NULL,
                doc_key TEXT NOT NULL,
                title TEXT NOT NULL,
                date TEXT NOT NULL,
                metadata TEXT DEFAULT '{}',
                created_at TEXT NOT NULL
            );
            """
        )
        conn.commit()

    png_bytes = _make_minimal_png(color=(50, 120, 50), size=(200, 120))
    status, receipt = asyncio.run(
        host_store.ingest(
            {
                "target_type": "company",
                "target": "MSFT",
                "content_type": "chart",
                "date": "2026-12-05",
                "file": _file_payload("legacy-chart.png", png_bytes),
            }
        )
    )
    assert status == 200
    assert receipt["image_id"] == "image:1"
    with sqlite3.connect(host_store.images_db) as conn:
        conn.row_factory = sqlite3.Row
        asset = conn.execute("SELECT size_bytes, mime, width, height FROM assets").fetchone()
        ref = conn.execute("SELECT source, doc_key, title FROM refs").fetchone()
    assert dict(asset) == {"size_bytes": len(png_bytes), "mime": "image/png", "width": 200, "height": 120}
    assert dict(ref) == {"source": "company-wiki", "doc_key": receipt["doc_id"], "title": "legacy-chart.png"}


# ---------------------------------------------------------------------------
# 2. Private Everflow extension: host_connectors.wiki_images + research_images.drain
# ---------------------------------------------------------------------------


def test_host_connectors_registers_wiki_post_ingest_only_when_company_wiki_enabled(
    tmp_path: Path,
) -> None:
    cfg = ResearchHostConfig(
        data_root=tmp_path,
        profile=DeploymentProfile.EVERFLOW,
        environ={"APP_ENV": "dalton"},
    )

    reg_disabled = ConnectorRegistry()
    host_connectors.register(reg_disabled, cfg, active_caps=frozenset())
    assert reg_disabled.wiki_post_ingest_hooks == []

    reg_enabled = ConnectorRegistry()
    host_connectors.register(reg_enabled, cfg, active_caps=frozenset({CapabilityId.COMPANY_WIKI}))
    assert len(reg_enabled.wiki_post_ingest_hooks) == 1


def test_wiki_images_hook_enqueues_pdf_and_docx_and_skips_other_suffixes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    drain_done = threading.Event()
    drain_calls: list[tuple[str | None, dict[str, str] | None]] = []

    def fake_drain(
        source: Any = None,
        seconds: int = 120,
        max_images: int = 48,
        proxy_ctx: Any = None,
        legacy_gmail_only: bool = False,
        max_jobs: Any = None,
        max_discoveries: Any = None,
        usage_date: Any = None,
        env: Any = None,
    ) -> dict[str, Any]:
        _ = (seconds, max_images, proxy_ctx, legacy_gmail_only, max_jobs, max_discoveries, usage_date)
        drain_calls.append((source, env))
        drain_done.set()
        return {"ok": True, "status": "ok"}

    drain_stub = create_autospec(research_images.drain, side_effect=fake_drain)
    monkeypatch.setattr(research_images, "drain", drain_stub)

    hook = wiki_images.make_wiki_image_post_ingest_hook(data_root=tmp_path)

    # Unsupported suffixes -> neither enqueue nor drain
    for suffix in (".png", ".jpg", ".md", ".txt", ""):
        hook(
            {
                "doc_id": "wiki:99",
                "original_path": str(tmp_path / f"sample{suffix}"),
                "original_suffix": suffix,
                "title": "sample.md",
                "date": "2026-12-01",
                "target_type": "company",
                "target": "NVDA",
                "source": "company-wiki",
                "tags": ["note"],
            }
        )
    queue_dir = tmp_path / "state" / "research-images" / "queue"
    assert not queue_dir.exists() or list(queue_dir.glob("*.json")) == []
    assert drain_calls == []

    # PDF -> enqueued with company metadata
    pdf_path = tmp_path / "wiki" / "companies" / "NVDA" / "originals" / "q3.pdf"
    hook(
        {
            "doc_id": "wiki:101",
            "original_path": str(pdf_path),
            "original_suffix": ".pdf",
            "title": "q3.md",
            "date": "2026-12-01",
            "target_type": "company",
            "target": "NVDA",
            "source": "sell-side",
            "tags": ["earnings"],
        }
    )
    assert drain_done.wait(timeout=3.0)
    drain_done.clear()

    pdf_key = research_images.sha("company-wiki\0wiki:101".encode())
    pdf_job = json.loads((queue_dir / f"{pdf_key}.json").read_text(encoding="utf-8"))
    assert pdf_job["source"] == "company-wiki"
    assert pdf_job["doc_key"] == "wiki:101"
    assert pdf_job["kind"] == "file"
    assert pdf_job["payload"] == {"path": str(pdf_path)}
    assert pdf_job["metadata"] == {
        "title": "q3.md",
        "date": "2026-12-01",
        "parent_document_id": "wiki:101",
        "original_source": "sell-side",
        "company": "NVDA",
        "sector": None,
        "tags": ["earnings"],
    }

    # DOCX -> enqueued with sector metadata
    docx_path = tmp_path / "wiki" / "sectors" / "ai-infra" / "originals" / "notes.docx"
    hook(
        {
            "doc_id": "wiki:102",
            "original_path": str(docx_path),
            "original_suffix": ".DOCX",
            "title": "notes.md",
            "date": "2026-12-02",
            "target_type": "sector",
            "target": "ai-infra",
            "source": "company-wiki",
            "tags": ["industry"],
        }
    )
    assert drain_done.wait(timeout=3.0)

    docx_key = research_images.sha("company-wiki\0wiki:102".encode())
    docx_job = json.loads((queue_dir / f"{docx_key}.json").read_text(encoding="utf-8"))
    assert docx_job["payload"] == {"path": str(docx_path)}
    assert docx_job["metadata"] == {
        "title": "notes.md",
        "date": "2026-12-02",
        "parent_document_id": "wiki:102",
        "original_source": "company-wiki",
        "company": None,
        "sector": "ai-infra",
        "tags": ["industry"],
    }


def test_wiki_images_hook_drain_env_injects_host_gemini_key_without_mutating_os_environ(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("DALTON_RESEARCH_HOST_TOKEN", "host-token-must-not-leak")

    host_env_file = tmp_path / "research-host.env"
    host_env_file.write_text("GEMINI_API_KEY=host-file-gemini-secret\n", encoding="utf-8")

    captured_envs: list[dict[str, str]] = []
    drain_done = threading.Event()

    def fake_drain(
        source: Any = None,
        seconds: int = 120,
        max_images: int = 48,
        proxy_ctx: Any = None,
        legacy_gmail_only: bool = False,
        max_jobs: Any = None,
        max_discoveries: Any = None,
        usage_date: Any = None,
        env: Any = None,
    ) -> dict[str, Any]:
        _ = (seconds, max_images, proxy_ctx, legacy_gmail_only, max_jobs, max_discoveries, usage_date)
        assert source == "company-wiki"
        assert isinstance(env, dict)
        captured_envs.append(dict(env))
        drain_done.set()
        return {"ok": True, "status": "ok"}

    drain_stub = create_autospec(research_images.drain, side_effect=fake_drain)
    monkeypatch.setattr(research_images, "drain", drain_stub)

    hook = wiki_images.make_wiki_image_post_ingest_hook(
        data_root=tmp_path,
        code_root=RUNTIME_ROOT,
        host_env_file=host_env_file,
    )
    hook(
        {
            "doc_id": "wiki:201",
            "original_path": str(tmp_path / "wiki" / "companies" / "NVDA" / "originals" / "deck.pdf"),
            "original_suffix": ".pdf",
            "title": "deck.md",
            "date": "2026-12-03",
            "target_type": "company",
            "target": "NVDA",
            "source": "company-wiki",
            "tags": ["deck"],
        }
    )

    assert drain_done.wait(timeout=3.0)
    assert len(captured_envs) == 1
    env = captured_envs[0]
    assert env["GEMINI_API_KEY"] == "host-file-gemini-secret"
    assert env["DALTON_RESEARCH_HOME"] == str(tmp_path.resolve())
    assert env["DALTON_RESEARCH_CODE"] == str(RUNTIME_ROOT.resolve())
    assert "DALTON_RESEARCH_HOST_TOKEN" not in env
    assert "GEMINI_API_KEY" not in os.environ


def test_research_images_drain_forwards_env_to_subprocess_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_envs: list[Any] = []

    def fake_run(args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_envs.append(kwargs.get("env"))
        return subprocess.CompletedProcess(args=args, returncode=0, stdout='{"ok": true, "status": "ok"}', stderr="")

    run_stub = create_autospec(subprocess.run, side_effect=fake_run)
    monkeypatch.setattr(subprocess, "run", run_stub)

    custom_env = {"PATH": "/usr/bin", "GEMINI_API_KEY": "subproc-only-key"}
    res_with_env = research_images.drain("company-wiki", env=custom_env)
    res_default = research_images.drain("company-wiki")

    assert res_with_env == {"ok": True, "status": "ok"}
    assert res_default == {"ok": True, "status": "ok"}
    assert seen_envs == [custom_env, None]


def test_research_host_runtime_pdf_ingest_triggers_wiki_images_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    host_env_file = tmp_path / "research-host.env"
    host_env_file.write_text("GEMINI_API_KEY=runtime-e2e-gemini-key\n", encoding="utf-8")

    drain_done = threading.Event()
    captured: list[tuple[str | None, dict[str, str] | None]] = []

    def fake_drain(
        source: Any = None,
        seconds: int = 120,
        max_images: int = 48,
        proxy_ctx: Any = None,
        legacy_gmail_only: bool = False,
        max_jobs: Any = None,
        max_discoveries: Any = None,
        usage_date: Any = None,
        env: Any = None,
    ) -> dict[str, Any]:
        _ = (seconds, max_images, proxy_ctx, legacy_gmail_only, max_jobs, max_discoveries, usage_date)
        captured.append((source, env))
        drain_done.set()
        return {"ok": True, "status": "ok"}

    monkeypatch.setattr(research_images, "drain", create_autospec(research_images.drain, side_effect=fake_drain))

    cfg = ResearchHostConfig(
        data_root=tmp_path,
        code_root=RUNTIME_ROOT,
        extra_modules=["host_connectors"],
        extra_python_paths=[str(RUNTIME_ROOT)],
        profile=DeploymentProfile.EVERFLOW,
        environ={"APP_ENV": "dalton"},
        host_env_file=host_env_file,
    )
    runtime = ResearchHostRuntime(
        cfg,
        capabilities_provider=lambda: frozenset({CapabilityId.COMPANY_WIKI}),
        external_access_loader=lambda: {},
    )
    runtime.wiki_store._cli_checked = True
    runtime.wiki_store._cli_module = None

    status, receipt = asyncio.run(
        runtime.wiki_store.ingest(
            {
                "target_type": "company",
                "target": "MSFT",
                "content_type": "report",
                "date": "2026-12-04",
                "file": _file_payload("msft-cloud.pdf", _make_minimal_pdf("Azure growth accelerated")),
            }
        )
    )
    assert status == 200
    assert receipt["status"] == "ingested"
    assert drain_done.wait(timeout=3.0)
    assert len(captured) == 1
    assert captured[0][0] == "company-wiki"
    assert captured[0][1] is not None
    assert captured[0][1]["GEMINI_API_KEY"] == "runtime-e2e-gemini-key"
    assert "GEMINI_API_KEY" not in os.environ

    key = research_images.sha(f"company-wiki\0{receipt['doc_id']}".encode())
    job_file = tmp_path / "state" / "research-images" / "queue" / f"{key}.json"
    assert job_file.is_file()


def test_wiki_images_hook_reruns_drain_when_ingest_arrives_during_active_drain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_started = threading.Event()
    allow_first_finish = threading.Event()
    second_done = threading.Event()
    call_count = 0

    def fake_drain(
        source: Any = None,
        seconds: int = 120,
        max_images: int = 48,
        proxy_ctx: Any = None,
        legacy_gmail_only: bool = False,
        max_jobs: Any = None,
        max_discoveries: Any = None,
        usage_date: Any = None,
        env: Any = None,
    ) -> dict[str, Any]:
        nonlocal call_count
        _ = (source, seconds, max_images, proxy_ctx, legacy_gmail_only, max_jobs, max_discoveries, usage_date, env)
        call_count += 1
        if call_count == 1:
            first_started.set()
            assert allow_first_finish.wait(timeout=3.0)
        elif call_count == 2:
            second_done.set()
        return {"ok": True, "status": "ok"}

    monkeypatch.setattr(research_images, "drain", create_autospec(research_images.drain, side_effect=fake_drain))
    hook = wiki_images.make_wiki_image_post_ingest_hook(data_root=tmp_path)

    hook(
        {
            "doc_id": "wiki:301",
            "original_path": str(tmp_path / "first.pdf"),
            "original_suffix": ".pdf",
            "title": "first.md",
            "date": "2026-12-05",
            "target_type": "company",
            "target": "NVDA",
            "source": "company-wiki",
            "tags": ["report"],
        }
    )
    assert first_started.wait(timeout=3.0)

    # Arrives while drain #1 is still running: must return immediately and schedule drain #2
    hook(
        {
            "doc_id": "wiki:302",
            "original_path": str(tmp_path / "second.pdf"),
            "original_suffix": ".pdf",
            "title": "second.md",
            "date": "2026-12-05",
            "target_type": "company",
            "target": "NVDA",
            "source": "company-wiki",
            "tags": ["report"],
        }
    )
    allow_first_finish.set()
    assert second_done.wait(timeout=3.0)
    assert call_count == 2

    queue_dir = tmp_path / "state" / "research-images" / "queue"
    for doc_id in ("wiki:301", "wiki:302"):
        assert (queue_dir / f"{research_images.sha(f'company-wiki\0{doc_id}'.encode())}.json").is_file()


def test_wiki_images_hook_retries_pending_drain_up_to_three_times_with_60s_delay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded_sleeps: list[float] = []
    drain_attempts: list[int] = []
    all_done = threading.Event()

    def fake_drain(
        source: Any = None,
        seconds: int = 120,
        max_images: int = 48,
        proxy_ctx: Any = None,
        legacy_gmail_only: bool = False,
        max_jobs: Any = None,
        max_discoveries: Any = None,
        usage_date: Any = None,
        env: Any = None,
    ) -> dict[str, Any]:
        _ = (source, seconds, max_images, proxy_ctx, legacy_gmail_only, max_jobs, max_discoveries, usage_date, env)
        drain_attempts.append(len(drain_attempts) + 1)
        if len(drain_attempts) == 4:
            all_done.set()
        return {"ok": True, "status": "pending", "reason": "worker lock held"}

    monkeypatch.setattr(research_images, "drain", create_autospec(research_images.drain, side_effect=fake_drain))
    hook = wiki_images.make_wiki_image_post_ingest_hook(
        data_root=tmp_path,
        sleep_fn=recorded_sleeps.append,
    )
    hook(
        {
            "doc_id": "wiki:401",
            "original_path": str(tmp_path / "pending.pdf"),
            "original_suffix": ".pdf",
            "title": "pending.md",
            "date": "2026-12-05",
            "target_type": "company",
            "target": "NVDA",
            "source": "company-wiki",
            "tags": ["report"],
        }
    )
    assert all_done.wait(timeout=3.0)
    # Give the background loop a brief moment to confirm no 5th attempt is issued
    for _ in range(20):
        if len(recorded_sleeps) == 3:
            break
        threading.Event().wait(0.01)
    assert drain_attempts == [1, 2, 3, 4]
    assert recorded_sleeps == [60.0, 60.0, 60.0]


def test_wiki_images_hook_continues_partial_drain_while_it_makes_progress(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    results = [
        {"ok": True, "status": "partial", "indexed": 3, "skipped": 0, "errors": 0},
        {"ok": True, "status": "partial", "indexed": 0, "skipped": 2, "errors": 0},
        {"ok": True, "status": "ok", "indexed": 1, "skipped": 0, "errors": 0},
    ]
    calls: list[int] = []
    done = threading.Event()

    def fake_drain(
        source: Any = None,
        seconds: int = 120,
        max_images: int = 48,
        proxy_ctx: Any = None,
        legacy_gmail_only: bool = False,
        max_jobs: Any = None,
        max_discoveries: Any = None,
        usage_date: Any = None,
        env: Any = None,
    ) -> dict[str, Any]:
        _ = (source, seconds, max_images, proxy_ctx, legacy_gmail_only, max_jobs, max_discoveries, usage_date, env)
        calls.append(1)
        if len(calls) >= len(results):
            done.set()
        return results[min(len(calls), len(results)) - 1]

    monkeypatch.setattr(research_images, "drain", create_autospec(research_images.drain, side_effect=fake_drain))
    hook = wiki_images.make_wiki_image_post_ingest_hook(data_root=tmp_path, sleep_fn=lambda _s: None)
    hook(
        {
            "doc_id": "wiki:501",
            "original_path": str(tmp_path / "long.pdf"),
            "original_suffix": ".pdf",
            "title": "long.md",
            "date": "2026-12-05",
            "target_type": "company",
            "target": "NVDA",
            "source": "company-wiki",
            "tags": ["report"],
        }
    )
    assert done.wait(timeout=3.0)
    threading.Event().wait(0.05)
    assert len(calls) == 3


def test_wiki_images_hook_partial_continuation_is_bounded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []

    def fake_drain(
        source: Any = None,
        seconds: int = 120,
        max_images: int = 48,
        proxy_ctx: Any = None,
        legacy_gmail_only: bool = False,
        max_jobs: Any = None,
        max_discoveries: Any = None,
        usage_date: Any = None,
        env: Any = None,
    ) -> dict[str, Any]:
        _ = (source, seconds, max_images, proxy_ctx, legacy_gmail_only, max_jobs, max_discoveries, usage_date, env)
        calls.append(1)
        # Page cursor moved but this pass found no images.
        return {"ok": True, "status": "partial", "indexed": 0, "skipped": 0, "errors": 0}

    monkeypatch.setattr(research_images, "drain", create_autospec(research_images.drain, side_effect=fake_drain))
    hook = wiki_images.make_wiki_image_post_ingest_hook(data_root=tmp_path, sleep_fn=lambda _s: None)
    hook(
        {
            "doc_id": "wiki:502",
            "original_path": str(tmp_path / "long.pdf"),
            "original_suffix": ".pdf",
            "title": "long.md",
            "date": "2026-12-05",
            "target_type": "company",
            "target": "NVDA",
            "source": "company-wiki",
            "tags": ["report"],
        }
    )
    for _ in range(300):
        if len(calls) >= 1 + wiki_images._PARTIAL_MAX_ROUNDS:
            break
        threading.Event().wait(0.01)
    threading.Event().wait(0.05)
    assert len(calls) == 1 + wiki_images._PARTIAL_MAX_ROUNDS


def test_wiki_images_hook_logs_warning_with_safe_fields_only_on_drain_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    drain_done = threading.Event()

    def fake_drain(
        source: Any = None,
        seconds: int = 120,
        max_images: int = 48,
        proxy_ctx: Any = None,
        legacy_gmail_only: bool = False,
        max_jobs: Any = None,
        max_discoveries: Any = None,
        usage_date: Any = None,
        env: Any = None,
    ) -> dict[str, Any]:
        _ = (source, seconds, max_images, proxy_ctx, legacy_gmail_only, max_jobs, max_discoveries, usage_date, env)
        try:
            return {
                "ok": False,
                "status": "partial",
                "error": "TimeoutExpired",
                "indexed": 1,
                "skipped": 2,
                "errors": 3,
                "path": "/Users/secret/private/deck.pdf",
                "api_key": "SUPER-SECRET-GEMINI-KEY",
            }
        finally:
            drain_done.set()

    monkeypatch.setattr(research_images, "drain", create_autospec(research_images.drain, side_effect=fake_drain))
    hook = wiki_images.make_wiki_image_post_ingest_hook(data_root=tmp_path)

    with caplog.at_level(logging.WARNING, logger="dalton-research-host"):
        hook(
            {
                "doc_id": "wiki:501",
                "original_path": str(tmp_path / "fail.pdf"),
                "original_suffix": ".pdf",
                "title": "fail.md",
                "date": "2026-12-05",
                "target_type": "company",
                "target": "NVDA",
                "source": "company-wiki",
                "tags": ["report"],
            }
        )
        assert drain_done.wait(timeout=3.0)
        for _ in range(50):
            if any("ok=False" in rec.getMessage() for rec in caplog.records):
                break
            threading.Event().wait(0.01)

    warnings = [rec.getMessage() for rec in caplog.records if rec.levelno == logging.WARNING]
    assert len(warnings) == 1
    msg = warnings[0]
    assert "status='partial'" in msg
    assert "error='TimeoutExpired'" in msg
    assert "indexed=1" in msg
    assert "skipped=2" in msg
    assert "errors=3" in msg
    assert "/Users/secret/private/deck.pdf" not in msg
    assert "SUPER-SECRET-GEMINI-KEY" not in msg
    assert "fail.pdf" not in msg


# ---------------------------------------------------------------------------
# 3. Historical backfill script: scripts/dalton/ops/prod/backfill_wiki_images.py
# ---------------------------------------------------------------------------


def _seed_backfill_fixture(tmp_path: Path) -> dict[str, Any]:
    store = OpenWikiStore(tmp_path)
    store.ensure_schema()

    def _write_doc(
        *,
        cat_type: str,
        cat_name: str,
        content_type: str,
        doc_date: str,
        md_name: str,
        created_at: str,
        source: str = "company-wiki",
        orig_name: str | None = None,
        orig_bytes: bytes | None = None,
        write_original_frontmatter: bool = True,
    ) -> tuple[str, Path | None]:
        subdir = "companies" if cat_type == "company" else "sectors"
        rel_md = f"wiki/{subdir}/{cat_name}/{md_name}"
        md_abs = tmp_path / rel_md
        md_abs.parent.mkdir(parents=True, exist_ok=True)
        orig_rel: str | None = None
        orig_abs: Path | None = None
        if orig_name is not None and orig_bytes is not None:
            orig_rel = f"wiki/{subdir}/{cat_name}/originals/{orig_name}"
            orig_abs = tmp_path / orig_rel
            orig_abs.parent.mkdir(parents=True, exist_ok=True)
            orig_abs.write_bytes(orig_bytes)
        fm = [
            "---",
            f"target_type: {cat_type}",
            f"target: {cat_name}",
            f"content_type: {content_type}",
            f"date: {doc_date}",
            f"source: {source}",
        ]
        if orig_rel and write_original_frontmatter:
            fm.append(f"original_file: {orig_rel}")
        fm.append("---")
        md_abs.write_text("\n".join(fm) + "\n\nBody text\n", encoding="utf-8")
        with sqlite3.connect(store.wiki_db) as conn:
            cur = conn.execute(
                "INSERT INTO documents (category_type, category_name, content_type, date, filename, filepath, created_at, tags, related) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (cat_type, cat_name, content_type, doc_date, md_name, rel_md, created_at, json.dumps([content_type]), "[]"),
            )
            doc_num = cur.lastrowid
            conn.commit()
        return f"wiki:{doc_num}", orig_abs

    # 1. Before --since (should be skipped)
    doc_old, _ = _write_doc(
        cat_type="company",
        cat_name="NVDA",
        content_type="report",
        doc_date="2026-11-27",
        md_name="old.md",
        created_at="2026-11-27T23:59:59+00:00",
        orig_name="old.pdf",
        orig_bytes=_make_minimal_pdf("old"),
    )
    # 2. On/after --since, already in queue (should be skipped)
    doc_existing, orig_existing = _write_doc(
        cat_type="company",
        cat_name="NVDA",
        content_type="report",
        doc_date="2026-11-28",
        md_name="existing.md",
        created_at="2026-11-28T08:00:00+00:00",
        orig_name="existing.pdf",
        orig_bytes=_make_minimal_pdf("existing"),
    )
    assert orig_existing is not None
    existing_enq = research_images.enqueue(
        "company-wiki",
        doc_existing,
        "file",
        {"path": str(orig_existing)},
        {"title": "existing.md", "date": "2026-11-28"},
        root=tmp_path,
    )
    # 3. Missing PDF after --since (candidate)
    doc_missing_pdf, orig_missing_pdf = _write_doc(
        cat_type="company",
        cat_name="TSM",
        content_type="research-report",
        doc_date="2026-11-29",
        md_name="tsm-note.md",
        created_at="2026-11-29T10:00:00+00:00",
        source="broker-desk",
        orig_name="tsm-note.pdf",
        orig_bytes=_make_minimal_pdf("tsm"),
    )
    # 4. Missing DOCX after --since (candidate)
    doc_missing_docx, orig_missing_docx = _write_doc(
        cat_type="sector",
        cat_name="cloud-ai",
        content_type="expert-call",
        doc_date="2026-12-01",
        md_name="cloud-call.md",
        created_at="2026-12-01T09:30:00+00:00",
        orig_name="cloud-call.docx",
        orig_bytes=_make_minimal_docx("cloud"),
    )
    # 5. Single PNG image after --since (should be skipped)
    doc_png, _ = _write_doc(
        cat_type="company",
        cat_name="NVDA",
        content_type="chart",
        doc_date="2026-12-02",
        md_name="chart.md",
        created_at="2026-12-02T11:00:00+00:00",
        orig_name="chart.png",
        orig_bytes=_make_minimal_png(),
    )
    # 6. Markdown-only note after --since (should be skipped)
    doc_md_only, _ = _write_doc(
        cat_type="company",
        cat_name="NVDA",
        content_type="note",
        doc_date="2026-12-02",
        md_name="plain.md",
        created_at="2026-12-02T12:00:00+00:00",
    )
    # 7. Same-stem PDF exists in originals/ but frontmatter lacks `original_file` (must be skipped, no guessing)
    doc_no_fm_orig, _ = _write_doc(
        cat_type="company",
        cat_name="NVDA",
        content_type="report",
        doc_date="2026-12-03",
        md_name="unlinked.md",
        created_at="2026-12-03T12:00:00+00:00",
        orig_name="unlinked.pdf",
        orig_bytes=_make_minimal_pdf("unlinked"),
        write_original_frontmatter=False,
    )

    return {
        "doc_old": doc_old,
        "doc_existing": doc_existing,
        "existing_job": existing_enq["job"],
        "doc_missing_pdf": doc_missing_pdf,
        "orig_missing_pdf": orig_missing_pdf,
        "doc_missing_docx": doc_missing_docx,
        "orig_missing_docx": orig_missing_docx,
        "doc_png": doc_png,
        "doc_md_only": doc_md_only,
        "doc_no_fm_orig": doc_no_fm_orig,
    }


def test_backfill_wiki_images_dry_run_does_not_write_queue(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fx = _seed_backfill_fixture(tmp_path)
    mod = _load_backfill_module()
    queue_dir = tmp_path / "state" / "research-images" / "queue"
    before_files = sorted(p.name for p in queue_dir.glob("*.json"))
    assert before_files == [f"{fx['existing_job']}.json"]

    rc = mod.main(["--data-root", str(tmp_path), "--since", "2026-11-28"])
    out = capsys.readouterr().out

    assert rc == 0
    assert sorted(p.name for p in queue_dir.glob("*.json")) == before_files
    assert fx["doc_missing_pdf"] in out
    assert fx["doc_missing_docx"] in out
    assert fx["doc_old"] not in out
    assert fx["doc_existing"] not in out
    assert fx["doc_png"] not in out
    assert fx["doc_md_only"] not in out
    assert fx["doc_no_fm_orig"] not in out
    assert "mode=dry-run" in out
    assert "candidates=2 enqueued=0" in out


def test_backfill_wiki_images_apply_enqueues_only_missing_and_never_drains(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fx = _seed_backfill_fixture(tmp_path)
    mod = _load_backfill_module()
    drain_stub = create_autospec(research_images.drain)
    monkeypatch.setattr(research_images, "drain", drain_stub)

    rc = mod.main(["--data-root", str(tmp_path), "--since", "2026-11-28", "--apply"])
    out = capsys.readouterr().out

    assert rc == 0
    assert "mode=apply" in out
    assert "candidates=2 enqueued=2" in out
    assert drain_stub.call_count == 0

    queue_dir = tmp_path / "state" / "research-images" / "queue"
    job_files = sorted(queue_dir.glob("*.json"))
    assert len(job_files) == 3

    jobs_by_doc_key = {
        json.loads(p.read_text(encoding="utf-8"))["doc_key"]: json.loads(p.read_text(encoding="utf-8"))
        for p in job_files
    }
    assert set(jobs_by_doc_key.keys()) == {
        fx["doc_existing"],
        fx["doc_missing_pdf"],
        fx["doc_missing_docx"],
    }

    pdf_job = jobs_by_doc_key[fx["doc_missing_pdf"]]
    assert pdf_job["source"] == "company-wiki"
    assert pdf_job["kind"] == "file"
    assert pdf_job["payload"] == {"path": str(fx["orig_missing_pdf"].resolve())}
    assert pdf_job["metadata"] == {
        "title": "tsm-note.md",
        "date": "2026-11-29",
        "parent_document_id": fx["doc_missing_pdf"],
        "original_source": "broker-desk",
        "company": "TSM",
        "sector": None,
        "tags": ["research-report"],
    }

    docx_job = jobs_by_doc_key[fx["doc_missing_docx"]]
    assert docx_job["payload"] == {"path": str(fx["orig_missing_docx"].resolve())}
    assert docx_job["metadata"] == {
        "title": "cloud-call.md",
        "date": "2026-12-01",
        "parent_document_id": fx["doc_missing_docx"],
        "original_source": "company-wiki",
        "company": None,
        "sector": "cloud-ai",
        "tags": ["expert-call"],
    }

    # Second --apply run is a no-op
    rc2 = mod.main(["--data-root", str(tmp_path), "--since", "2026-11-28", "--apply"])
    out2 = capsys.readouterr().out
    assert rc2 == 0
    assert "candidates=0 enqueued=0" in out2
    assert drain_stub.call_count == 0
