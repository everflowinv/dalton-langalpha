#!/usr/bin/env python3
"""Isolated SQLite store and two-stage gemini-embedding-2 indexer for dalton-wechat-mp."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import sqlite3
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_DEFAULT_CODE_ROOT = Path(__file__).resolve().parents[2]

SOURCE_ID = "wechat-mp"
DOC_PREFIX = "wxmp:"
AE_PREFIX = "alphaengine:"
BODY_PREFIX = "body:"

API_MODEL = "gemini-embedding-2"
DIMS = 3072
MAX_CHUNK_CHARS = 1500
CHUNK_OVERLAP = 150

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？；.!?;])\s*")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def resolve_research_roots(default_code_root: Path = _DEFAULT_CODE_ROOT) -> tuple[Path, Path]:
    raw_code = os.environ.get("DALTON_RESEARCH_CODE", "").strip()
    raw_home = os.environ.get("DALTON_RESEARCH_HOME", "").strip()
    code_root = Path(raw_code).expanduser().resolve() if raw_code else default_code_root.resolve()
    home_root = (
        Path(raw_home).expanduser().resolve()
        if raw_home
        else (Path.home() / "Library" / "Application Support" / "Everflow" / "research")
    )
    return code_root, home_root


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def safe_doc_filename(doc_id: str) -> str:
    cleaned = _SAFE_FILENAME_RE.sub("_", str(doc_id or "").strip()).strip("._")
    return cleaned or hashlib.sha256(str(doc_id).encode("utf-8")).hexdigest()[:16]


def atomic_write_json(path: Path, data: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        os.chmod(tmp, 0o600)
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def split_text(body: str, max_chars: int = MAX_CHUNK_CHARS, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Split plain text into ~max_chars chunks along paragraph/sentence boundaries."""
    text = str(body or "").strip()
    if not text:
        return []
    if max_chars <= 0:
        raise ValueError("max_chars must be positive")
    step = max(1, max_chars - max(0, min(overlap, max_chars - 1)))

    pieces: list[str] = []
    for para in re.split(r"\r?\n\s*\r?\n+", text):
        para = para.strip()
        if not para:
            continue
        if len(para) <= max_chars:
            pieces.append(para)
            continue
        # Split long paragraphs along sentence boundaries, falling back to hard slices with overlap.
        sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(para) if s.strip()]
        for sent in sentences:
            if len(sent) <= max_chars:
                pieces.append(sent)
                continue
            start = 0
            while start < len(sent):
                end = min(len(sent), start + max_chars)
                pieces.append(sent[start:end])
                if end >= len(sent):
                    break
                start += step

    chunks: list[str] = []
    current = ""
    for piece in pieces:
        if not current:
            current = piece
        elif len(current) + 2 + len(piece) <= max_chars:
            current = f"{current}\n\n{piece}"
        else:
            chunks.append(current)
            current = piece
    if current:
        chunks.append(current)
    return chunks


def load_market_digest_module(code_root: Path | None = None) -> Any:
    resolved_code = Path(code_root) if code_root is not None else resolve_research_roots()[0]
    script_path = resolved_code / "skills" / "market-digest" / "scripts" / "market_digest_cli.py"
    spec = importlib.util.spec_from_file_location("wechat_mp_market_digest", script_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load market_digest_cli from {script_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def make_default_embedder(code_root: Path | None = None) -> Callable[[list[str]], list[list[float]]]:
    """Reuse market_digest_cli.embed_texts with gemini-embedding-2."""
    md = load_market_digest_module(code_root)
    config = {"embedding": {"model": API_MODEL, "dimensions": DIMS}}

    def _embed(texts: list[str]) -> list[list[float]]:
        return md.embed_texts(texts, config)

    return _embed


def _default_image_enqueue(
    code_root: Path,
    root: Path,
    *,
    ae_doc_id: str,
    title: str,
    publish_date: str,
    account_name: str,
) -> dict[str, Any]:
    scripts_dir = str(code_root / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from research_images import enqueue

    return enqueue(
        SOURCE_ID,
        f"{AE_PREFIX}{ae_doc_id}",
        "tmtb",
        {"doc_id": ae_doc_id},
        {
            "title": title or account_name or ae_doc_id,
            "date": publish_date,
            "original_source": account_name,
            "parent_document_id": f"{DOC_PREFIX}{ae_doc_id}",
            "date_basis": "AlphaEngine 公众号发布日期",
        },
        root=root,
    )


class Store:
    """Isolated SQLite archive for WeChat Official Account articles."""

    def __init__(self, root: Path | str | None = None, *, code_root: Path | str | None = None):
        default_code, default_home = resolve_research_roots()
        self.root = Path(root).expanduser().resolve() if root is not None else default_home
        self.code_root = Path(code_root).expanduser().resolve() if code_root is not None else default_code
        self.home = self.root / "state" / SOURCE_ID
        self.db = self.home / "index.sqlite"
        self.originals_dir = self.home / "originals"

    @contextlib.contextmanager
    def connect(self, write: bool = False):
        if write:
            self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(self.home, 0o700)
            conn = sqlite3.connect(self.db, timeout=30)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS documents (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  ae_doc_id TEXT NOT NULL UNIQUE,
                  institution_id TEXT NOT NULL,
                  account_name TEXT NOT NULL,
                  title TEXT NOT NULL,
                  published_at TEXT,
                  publish_date TEXT NOT NULL,
                  source_url TEXT,
                  content_sha256 TEXT NOT NULL,
                  body TEXT NOT NULL,
                  raw_path TEXT,
                  status TEXT NOT NULL DEFAULT 'pending_embed',
                  embedding_model TEXT,
                  dimensions INTEGER,
                  created_at TEXT NOT NULL,
                  indexed_at TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_wechat_docs_date
                  ON documents(publish_date DESC);
                CREATE INDEX IF NOT EXISTS idx_wechat_docs_account
                  ON documents(account_name, publish_date DESC);

                CREATE TABLE IF NOT EXISTS aliases (
                  alias_key TEXT PRIMARY KEY,
                  doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS chunks (
                  doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
                  chunk_index INTEGER NOT NULL,
                  content TEXT NOT NULL,
                  embedding BLOB NOT NULL,
                  PRIMARY KEY (doc_id, chunk_index)
                );

                CREATE TABLE IF NOT EXISTS sync_state (
                  institution_id TEXT PRIMARY KEY,
                  account_name TEXT NOT NULL,
                  last_covered_date TEXT,
                  last_seen_publish_at TEXT,
                  consecutive_failures INTEGER NOT NULL DEFAULT 0,
                  last_error TEXT,
                  updated_at TEXT NOT NULL
                );
                """
            )
            os.chmod(self.db, 0o600)
        else:
            conn = sqlite3.connect(self.db.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
            conn.execute("PRAGMA query_only=ON")
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def ensure_schema(self) -> None:
        with self.connect(write=True):
            pass

    def has_alias(self, alias_key: str) -> bool:
        if not self.db.exists():
            return False
        with self.connect(write=False) as conn:
            row = conn.execute("SELECT 1 FROM aliases WHERE alias_key = ?", (alias_key,)).fetchone()
            return row is not None

    def existing_ae_doc_ids(self) -> set[str]:
        if not self.db.exists():
            return set()
        with self.connect(write=False) as conn:
            ids = {str(r[0]) for r in conn.execute("SELECT ae_doc_id FROM documents").fetchall()}
            for (alias_key,) in conn.execute(
                "SELECT alias_key FROM aliases WHERE alias_key LIKE ?",
                (AE_PREFIX + "%",),
            ).fetchall():
                ids.add(str(alias_key)[len(AE_PREFIX) :])
            return ids

    def save_original(self, ae_doc_id: str, raw_payload: dict[str, Any]) -> str:
        self.originals_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.originals_dir, 0o700)
        target = self.originals_dir / f"{safe_doc_filename(ae_doc_id)}.json"
        if not target.exists():
            atomic_write_json(target, raw_payload)
        return str(target.relative_to(self.root))

    def capture(
        self,
        *,
        ae_doc_id: str,
        institution_id: str,
        account_name: str,
        title: str,
        body: str,
        publish_date: str,
        published_at: str | None = None,
        source_url: str | None = None,
        raw_payload: dict[str, Any] | None = None,
        enqueue_images: bool = True,
        image_enqueuer: Callable[..., dict[str, Any] | None] | None = None,
    ) -> dict[str, Any]:
        """Stage 1: persist original response, deduplicate, and store text as pending_embed."""
        doc_id_str = str(ae_doc_id or "").strip()
        if not doc_id_str:
            raise ValueError("empty_ae_doc_id")
        if not str(body or "").strip():
            raise ValueError("empty_wechat_mp_body")
        body_str = str(body)
        content_sha = sha256_text(body_str)
        ae_alias = f"{AE_PREFIX}{doc_id_str}"
        body_alias = f"{BODY_PREFIX}{content_sha}"

        raw_rel_path: str | None = None
        if raw_payload is not None:
            raw_rel_path = self.save_original(doc_id_str, raw_payload)

        with self.connect(write=True) as conn, conn:
            ae_row = conn.execute(
                "SELECT doc_id FROM aliases WHERE alias_key = ?",
                (ae_alias,),
            ).fetchone()
            body_row = conn.execute(
                "SELECT doc_id FROM aliases WHERE alias_key = ?",
                (body_alias,),
            ).fetchone()

            if ae_row is not None:
                did = int(ae_row["doc_id"])
                conn.execute("INSERT OR IGNORE INTO aliases(alias_key, doc_id) VALUES(?, ?)", (body_alias, did))
                reused = True
                dedup_reason = "alphaengine_id"
            elif body_row is not None:
                did = int(body_row["doc_id"])
                conn.execute("INSERT OR IGNORE INTO aliases(alias_key, doc_id) VALUES(?, ?)", (ae_alias, did))
                reused = True
                dedup_reason = "body_sha256"
            else:
                cur = conn.execute(
                    """
                    INSERT INTO documents(
                      ae_doc_id, institution_id, account_name, title,
                      published_at, publish_date, source_url, content_sha256,
                      body, raw_path, status, created_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending_embed', ?)
                    """,
                    (
                        doc_id_str,
                        str(institution_id or "").strip(),
                        str(account_name or "").strip(),
                        str(title or "").strip() or doc_id_str,
                        published_at,
                        str(publish_date or "").strip(),
                        source_url,
                        content_sha,
                        body_str,
                        raw_rel_path,
                        now_iso(),
                    ),
                )
                did = int(cur.lastrowid)
                conn.execute("INSERT OR IGNORE INTO aliases(alias_key, doc_id) VALUES(?, ?)", (ae_alias, did))
                conn.execute("INSERT OR IGNORE INTO aliases(alias_key, doc_id) VALUES(?, ?)", (body_alias, did))
                reused = False
                dedup_reason = None

            doc_row = conn.execute("SELECT ae_doc_id, status, raw_path FROM documents WHERE id = ?", (did,)).fetchone()

        image_job = None
        if enqueue_images and not reused:
            if image_enqueuer is not None:
                image_job = image_enqueuer(
                    ae_doc_id=doc_id_str,
                    title=str(title or "").strip() or doc_id_str,
                    publish_date=str(publish_date or "").strip(),
                    account_name=str(account_name or "").strip(),
                )
            else:
                image_job = _default_image_enqueue(
                    self.code_root,
                    self.root,
                    ae_doc_id=doc_id_str,
                    title=str(title or "").strip() or doc_id_str,
                    publish_date=str(publish_date or "").strip(),
                    account_name=str(account_name or "").strip(),
                )

        canonical_ae_id = str(doc_row["ae_doc_id"])
        return {
            "ok": True,
            "doc_id_int": did,
            "document_id": f"{DOC_PREFIX}{canonical_ae_id}",
            "ae_doc_id": doc_id_str,
            "content_sha256": content_sha,
            "reused": reused,
            "dedup_reason": dedup_reason,
            "status": str(doc_row["status"]),
            "raw_path": doc_row["raw_path"] or raw_rel_path,
            "image_job": image_job,
        }

    def index_pending(
        self,
        embed: Callable[[list[str]], list[list[float]]] | None = None,
        *,
        max_docs: int = 500,
    ) -> dict[str, Any]:
        """Stage 2: chunk and embed pending_embed docs; failures leave docs pending for retry."""
        import numpy as np

        self.ensure_schema()
        lock_file = (self.home / "index.lock").open("w", encoding="utf-8")
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_file.close()
            return {"ok": True, "status": "pending", "reason": "index_worker_running", **self.status()}

        done = 0
        chunks_done = 0
        error_msg: str | None = None
        failed_doc_id: str | None = None
        try:
            with self.connect(write=False) as conn:
                rows = conn.execute(
                    "SELECT * FROM documents WHERE status = 'pending_embed' ORDER BY id LIMIT ?",
                    (max_docs,),
                ).fetchall()
            if not rows:
                return {"ok": True, "indexed_this_run": 0, "chunks": 0, **self.status()}

            embed_fn = embed if embed is not None else make_default_embedder(self.code_root)
            for row in rows:
                chunks = split_text(row["body"], max_chars=MAX_CHUNK_CHARS, overlap=CHUNK_OVERLAP)
                if not chunks:
                    continue
                prefixed = [
                    f"{row['account_name']} | {row['title']} | {row['publish_date']}\n{chunk}"
                    for chunk in chunks
                ]
                try:
                    vectors = embed_fn(prefixed)
                    if len(vectors) != len(chunks):
                        raise ValueError(f"embedding_count_mismatch: {len(vectors)} != {len(chunks)}")
                    arrays = [np.asarray(v, dtype=np.float32) for v in vectors]
                    if any(
                        arr.shape != (DIMS,) or not np.isfinite(arr).all() or not float(np.linalg.norm(arr))
                        for arr in arrays
                    ):
                        raise ValueError("invalid_embedding_dimensions_or_values")
                except (Exception, SystemExit) as exc:
                    failed_doc_id = str(row["ae_doc_id"])
                    error_msg = f"{type(exc).__name__}: {exc}"
                    break

                with self.connect(write=True) as conn, conn:
                    conn.execute("DELETE FROM chunks WHERE doc_id = ?", (row["id"],))
                    conn.executemany(
                        "INSERT INTO chunks(doc_id, chunk_index, content, embedding) VALUES(?, ?, ?, ?)",
                        [(row["id"], i, txt, vec.tobytes()) for i, (txt, vec) in enumerate(zip(chunks, arrays))],
                    )
                    conn.execute(
                        """
                        UPDATE documents
                        SET status = 'indexed', indexed_at = ?, embedding_model = ?, dimensions = ?
                        WHERE id = ?
                        """,
                        (now_iso(), API_MODEL, DIMS, row["id"]),
                    )
                done += 1
                chunks_done += len(chunks)

            result: dict[str, Any] = {
                "ok": error_msg is None,
                "indexed_this_run": done,
                "chunks_this_run": chunks_done,
                **self.status(),
            }
            if error_msg is not None:
                result["failed_doc_id"] = failed_doc_id
                result["error"] = error_msg
            return result
        finally:
            lock_file.close()

    def get_sync_states(self) -> dict[str, dict[str, Any]]:
        if not self.db.exists():
            return {}
        with self.connect(write=False) as conn:
            rows = conn.execute("SELECT * FROM sync_state").fetchall()
            return {str(r["institution_id"]): dict(r) for r in rows}

    def update_sync_state(
        self,
        institution_id: str,
        account_name: str,
        *,
        last_covered_date: str | None = None,
        last_seen_publish_at: str | None = None,
        reset_failures: bool = True,
        last_error: str | None = None,
    ) -> None:
        with self.connect(write=True) as conn, conn:
            existing = conn.execute(
                "SELECT last_covered_date, last_seen_publish_at, consecutive_failures, last_error FROM sync_state WHERE institution_id = ?",
                (institution_id,),
            ).fetchone()
            prev_covered = existing["last_covered_date"] if existing else None
            prev_seen = existing["last_seen_publish_at"] if existing else None
            prev_fail = int(existing["consecutive_failures"]) if existing else 0
            prev_err = existing["last_error"] if existing else None

            new_covered = last_covered_date
            if prev_covered and new_covered and new_covered < prev_covered:
                new_covered = prev_covered
            elif new_covered is None:
                new_covered = prev_covered

            new_seen = last_seen_publish_at
            if prev_seen and new_seen and new_seen < prev_seen:
                new_seen = prev_seen
            elif new_seen is None:
                new_seen = prev_seen

            failures = 0 if reset_failures else prev_fail
            err = None if reset_failures else (last_error if last_error is not None else prev_err)

            conn.execute(
                """
                INSERT INTO sync_state(
                  institution_id, account_name, last_covered_date,
                  last_seen_publish_at, consecutive_failures, last_error, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(institution_id) DO UPDATE SET
                  account_name = excluded.account_name,
                  last_covered_date = excluded.last_covered_date,
                  last_seen_publish_at = excluded.last_seen_publish_at,
                  consecutive_failures = excluded.consecutive_failures,
                  last_error = excluded.last_error,
                  updated_at = excluded.updated_at
                """,
                (institution_id, account_name, new_covered, new_seen, failures, err, now_iso()),
            )

    def record_account_failure(
        self,
        institution_id: str,
        account_name: str,
        error: str,
    ) -> int:
        with self.connect(write=True) as conn, conn:
            existing = conn.execute(
                "SELECT last_covered_date, last_seen_publish_at, consecutive_failures FROM sync_state WHERE institution_id = ?",
                (institution_id,),
            ).fetchone()
            prev_covered = existing["last_covered_date"] if existing else None
            prev_seen = existing["last_seen_publish_at"] if existing else None
            failures = (int(existing["consecutive_failures"]) if existing else 0) + 1
            conn.execute(
                """
                INSERT INTO sync_state(
                  institution_id, account_name, last_covered_date,
                  last_seen_publish_at, consecutive_failures, last_error, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(institution_id) DO UPDATE SET
                  account_name = excluded.account_name,
                  consecutive_failures = excluded.consecutive_failures,
                  last_error = excluded.last_error,
                  updated_at = excluded.updated_at
                """,
                (institution_id, account_name, prev_covered, prev_seen, failures, str(error)[:300], now_iso()),
            )
            return failures

    def status(self) -> dict[str, Any]:
        if not self.db.exists():
            return {
                "documents": 0,
                "indexed_documents": 0,
                "pending_documents": 0,
                "chunks": 0,
                "aliases": 0,
                "earliest_date": None,
                "latest_date": None,
                "model": API_MODEL,
                "dimensions": DIMS,
            }
        with self.connect(write=False) as conn:
            docs, indexed, pending, earliest, latest = conn.execute(
                """
                SELECT
                  COUNT(*),
                  SUM(status = 'indexed'),
                  SUM(status = 'pending_embed'),
                  MIN(publish_date),
                  MAX(publish_date)
                FROM documents
                WHERE status != 'excluded'
                """
            ).fetchone()
            chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            aliases = conn.execute("SELECT COUNT(*) FROM aliases").fetchone()[0]
        return {
            "documents": int(docs or 0),
            "indexed_documents": int(indexed or 0),
            "pending_documents": int(pending or 0),
            "chunks": int(chunks or 0),
            "aliases": int(aliases or 0),
            "earliest_date": earliest,
            "latest_date": latest,
            "model": API_MODEL,
            "dimensions": DIMS,
        }
