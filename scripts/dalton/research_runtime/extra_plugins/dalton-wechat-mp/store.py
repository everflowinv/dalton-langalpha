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

    def _ensure_schema_on_conn(self, conn: sqlite3.Connection) -> None:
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
              image_enqueue_status TEXT NOT NULL DEFAULT 'skipped',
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
              query_start_date TEXT,
              consecutive_failures INTEGER NOT NULL DEFAULT 0,
              last_failure_date TEXT,
              last_error TEXT,
              updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS daily_usage (
              usage_date TEXT NOT NULL,
              scope TEXT NOT NULL,
              reads INTEGER NOT NULL DEFAULT 0,
              updated_at TEXT NOT NULL,
              PRIMARY KEY (usage_date, scope)
            );
            """
        )
        doc_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(documents)").fetchall()}
        if "image_enqueue_status" not in doc_cols:
            conn.execute("ALTER TABLE documents ADD COLUMN image_enqueue_status TEXT NOT NULL DEFAULT 'skipped'")
        sync_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(sync_state)").fetchall()}
        if "query_start_date" not in sync_cols:
            conn.execute("ALTER TABLE sync_state ADD COLUMN query_start_date TEXT")
        if "last_failure_date" not in sync_cols:
            conn.execute("ALTER TABLE sync_state ADD COLUMN last_failure_date TEXT")

    @contextlib.contextmanager
    def connect(self, write: bool = False):
        if write:
            self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(self.home, 0o700)
            conn = sqlite3.connect(self.db, timeout=30)
            self._ensure_schema_on_conn(conn)
            os.chmod(self.db, 0o600)
        else:
            conn = sqlite3.connect(self.db.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
            conn.execute("PRAGMA query_only=ON")
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    @contextlib.contextmanager
    def _write_immediate_tx(self):
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.home, 0o700)
        conn = sqlite3.connect(self.db, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            self._ensure_schema_on_conn(conn)
            os.chmod(self.db, 0o600)
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        finally:
            conn.close()

    @contextlib.contextmanager
    def acquire_sync_lock(self, *, blocking: bool = False):
        """Shared exclusive lock across daily sync and nightly backfill."""
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.home, 0o700)
        lock_path = self.home / "sync.lock"
        fh = lock_path.open("a+", encoding="utf-8")
        os.chmod(lock_path, 0o600)
        mode = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        acquired = False
        try:
            try:
                fcntl.flock(fh, mode)
                acquired = True
            except BlockingIOError:
                acquired = False
            yield acquired
        finally:
            if acquired:
                try:
                    fcntl.flock(fh, fcntl.LOCK_UN)
                except OSError:
                    pass
            fh.close()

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
        defer_image_enqueue: bool = False,
        image_enqueuer: Callable[..., dict[str, Any] | None] | None = None,
    ) -> dict[str, Any]:
        """Stage 1: persist original response, deduplicate atomically, and store text or no_body marker."""
        doc_id_str = str(ae_doc_id or "").strip()
        if not doc_id_str:
            raise ValueError("empty_ae_doc_id")
        body_str = str(body or "")
        has_body = bool(body_str.strip())
        content_sha = sha256_text(body_str) if has_body else ""
        ae_alias = f"{AE_PREFIX}{doc_id_str}"
        body_alias = f"{BODY_PREFIX}{content_sha}" if has_body else None
        doc_status = "pending_embed" if has_body else "no_body"
        img_status = "pending" if enqueue_images else "skipped"

        raw_rel_path: str | None = None
        if raw_payload is not None:
            raw_rel_path = self.save_original(doc_id_str, raw_payload)

        with self._write_immediate_tx() as conn:
            ae_row = conn.execute(
                "SELECT doc_id FROM aliases WHERE alias_key = ?",
                (ae_alias,),
            ).fetchone()
            body_row = (
                conn.execute("SELECT doc_id FROM aliases WHERE alias_key = ?", (body_alias,)).fetchone()
                if body_alias is not None
                else None
            )

            if ae_row is not None:
                did = int(ae_row["doc_id"])
                if body_alias is not None:
                    conn.execute("INSERT OR IGNORE INTO aliases(alias_key, doc_id) VALUES(?, ?)", (body_alias, did))
                reused = True
                dedup_reason = "alphaengine_id"
            elif body_row is not None:
                did = int(body_row["doc_id"])
                conn.execute("INSERT OR IGNORE INTO aliases(alias_key, doc_id) VALUES(?, ?)", (ae_alias, did))
                reused = True
                dedup_reason = "body_sha256"
            else:
                try:
                    cur = conn.execute(
                        """
                        INSERT INTO documents(
                          ae_doc_id, institution_id, account_name, title,
                          published_at, publish_date, source_url, content_sha256,
                          body, raw_path, status, image_enqueue_status, created_at
                        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                            body_str if has_body else "",
                            raw_rel_path,
                            doc_status,
                            img_status,
                            now_iso(),
                        ),
                    )
                    did = int(cur.lastrowid)
                    conn.execute("INSERT OR IGNORE INTO aliases(alias_key, doc_id) VALUES(?, ?)", (ae_alias, did))
                    if body_alias is not None:
                        conn.execute("INSERT OR IGNORE INTO aliases(alias_key, doc_id) VALUES(?, ?)", (body_alias, did))
                    reused = False
                    dedup_reason = None
                except sqlite3.IntegrityError:
                    existing = conn.execute(
                        "SELECT id FROM documents WHERE ae_doc_id = ?",
                        (doc_id_str,),
                    ).fetchone()
                    if existing is None:
                        raise
                    did = int(existing["id"])
                    conn.execute("INSERT OR IGNORE INTO aliases(alias_key, doc_id) VALUES(?, ?)", (ae_alias, did))
                    if body_alias is not None:
                        conn.execute("INSERT OR IGNORE INTO aliases(alias_key, doc_id) VALUES(?, ?)", (body_alias, did))
                    reused = True
                    dedup_reason = "alphaengine_id"

            doc_row = conn.execute(
                "SELECT ae_doc_id, status, raw_path, image_enqueue_status FROM documents WHERE id = ?",
                (did,),
            ).fetchone()

        image_job: dict[str, Any] | None = None
        final_img_status = str(doc_row["image_enqueue_status"])
        if enqueue_images and not reused and not defer_image_enqueue:
            try:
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
                with self._write_immediate_tx() as conn:
                    conn.execute(
                        "UPDATE documents SET image_enqueue_status = 'enqueued' WHERE id = ?",
                        (did,),
                    )
                final_img_status = "enqueued"
            except Exception as exc:
                image_job = {"ok": False, "status": "pending", "error": f"E_IMAGE_ENQUEUE:{type(exc).__name__}"}

        canonical_ae_id = str(doc_row["ae_doc_id"])
        return {
            "ok": True,
            "doc_id_int": did,
            "document_id": f"{DOC_PREFIX}{canonical_ae_id}",
            "ae_doc_id": doc_id_str,
            "content_sha256": content_sha,
            "reused": reused,
            "dedup_reason": dedup_reason,
            "no_body": not has_body,
            "status": str(doc_row["status"]),
            "image_enqueue_status": final_img_status,
            "raw_path": doc_row["raw_path"] or raw_rel_path,
            "image_job": image_job,
        }

    def enqueue_pending_images(
        self,
        *,
        max_jobs: int | None = None,
        image_enqueuer: Callable[..., dict[str, Any] | None] | None = None,
    ) -> dict[str, Any]:
        """Idempotently enqueue image jobs for documents left in image_enqueue_status='pending'."""
        if not self.db.exists():
            return {"enqueued": 0, "failed": 0, "remaining_pending": 0}
        with self.connect(write=False) as conn:
            total_pending = int(
                conn.execute("SELECT COUNT(*) FROM documents WHERE image_enqueue_status = 'pending'").fetchone()[0]
            )
            if total_pending == 0 or (max_jobs is not None and max_jobs <= 0):
                return {"enqueued": 0, "failed": 0, "remaining_pending": total_pending}
            if max_jobs is not None:
                rows = conn.execute(
                    """
                    SELECT id, ae_doc_id, title, publish_date, account_name
                    FROM documents
                    WHERE image_enqueue_status = 'pending'
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (int(max_jobs),),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT id, ae_doc_id, title, publish_date, account_name
                    FROM documents
                    WHERE image_enqueue_status = 'pending'
                    ORDER BY id ASC
                    """
                ).fetchall()

        enqueued = 0
        failed = 0
        for row in rows:
            try:
                if image_enqueuer is not None:
                    image_enqueuer(
                        ae_doc_id=str(row["ae_doc_id"]),
                        title=str(row["title"]),
                        publish_date=str(row["publish_date"]),
                        account_name=str(row["account_name"]),
                    )
                else:
                    _default_image_enqueue(
                        self.code_root,
                        self.root,
                        ae_doc_id=str(row["ae_doc_id"]),
                        title=str(row["title"]),
                        publish_date=str(row["publish_date"]),
                        account_name=str(row["account_name"]),
                    )
                with self._write_immediate_tx() as conn:
                    conn.execute(
                        "UPDATE documents SET image_enqueue_status = 'enqueued' WHERE id = ?",
                        (int(row["id"]),),
                    )
                enqueued += 1
            except Exception:
                failed += 1

        with self.connect(write=False) as conn:
            remaining = int(
                conn.execute("SELECT COUNT(*) FROM documents WHERE image_enqueue_status = 'pending'").fetchone()[0]
            )
        return {"enqueued": enqueued, "failed": failed, "remaining_pending": remaining}

    def get_daily_usage(self, usage_date: str) -> dict[str, Any]:
        """Return persisted daily read counters for the given Asia/Shanghai date."""
        if not self.db.exists():
            return {"total": 0, "accounts": {}, "image_discover": 0}
        with self.connect(write=False) as conn:
            rows = conn.execute(
                "SELECT scope, reads FROM daily_usage WHERE usage_date = ?",
                (usage_date,),
            ).fetchall()
        total = 0
        image_discover = 0
        accounts: dict[str, int] = {}
        for row in rows:
            scope = str(row["scope"])
            reads = int(row["reads"] or 0)
            if scope == "__total__":
                total = reads
            elif scope == "image_discover":
                image_discover = reads
            elif scope.startswith("account:"):
                accounts[scope[len("account:") :]] = reads
        return {"total": total, "accounts": accounts, "image_discover": image_discover}

    def record_daily_read(
        self,
        usage_date: str,
        *,
        institution_id: str | None = None,
        count: int = 1,
        is_image_discover: bool = False,
    ) -> dict[str, int]:
        """Atomically increment persisted daily reads for total, optional account, or image discovery."""
        delta = int(count)
        if delta <= 0:
            cur = self.get_daily_usage(usage_date)
            return {
                "total": cur["total"],
                "account": cur["accounts"].get(institution_id, 0) if institution_id else 0,
            }
        ts = now_iso()
        with self._write_immediate_tx() as conn:
            conn.execute(
                """
                INSERT INTO daily_usage(usage_date, scope, reads, updated_at)
                VALUES(?, '__total__', ?, ?)
                ON CONFLICT(usage_date, scope) DO UPDATE SET
                  reads = reads + excluded.reads,
                  updated_at = excluded.updated_at
                """,
                (usage_date, delta, ts),
            )
            acc_val = 0
            if institution_id:
                acc_scope = f"account:{institution_id}"
                conn.execute(
                    """
                    INSERT INTO daily_usage(usage_date, scope, reads, updated_at)
                    VALUES(?, ?, ?, ?)
                    ON CONFLICT(usage_date, scope) DO UPDATE SET
                      reads = reads + excluded.reads,
                      updated_at = excluded.updated_at
                    """,
                    (usage_date, acc_scope, delta, ts),
                )
                acc_val = int(
                    conn.execute(
                        "SELECT reads FROM daily_usage WHERE usage_date = ? AND scope = ?",
                        (usage_date, acc_scope),
                    ).fetchone()[0]
                )
            if is_image_discover:
                conn.execute(
                    """
                    INSERT INTO daily_usage(usage_date, scope, reads, updated_at)
                    VALUES(?, 'image_discover', ?, ?)
                    ON CONFLICT(usage_date, scope) DO UPDATE SET
                      reads = reads + excluded.reads,
                      updated_at = excluded.updated_at
                    """,
                    (usage_date, delta, ts),
                )
            tot_val = int(
                conn.execute(
                    "SELECT reads FROM daily_usage WHERE usage_date = ? AND scope = '__total__'",
                    (usage_date,),
                ).fetchone()[0]
            )
        return {"total": tot_val, "account": acc_val}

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
                    exc_text = str(exc) if isinstance(exc, ValueError) else ""
                    if exc_text.startswith("embedding_count_mismatch"):
                        error_msg = "E_EMBED_COUNT_MISMATCH"
                    elif exc_text == "invalid_embedding_dimensions_or_values":
                        error_msg = "E_EMBED_INVALID_VECTOR"
                    else:
                        error_msg = f"E_EMBED_FAILED:{type(exc).__name__}"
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
        query_start_date: str | None = None,
        clear_query_start: bool = False,
        reset_failures: bool = True,
        last_error: str | None = None,
    ) -> None:
        with self._write_immediate_tx() as conn:
            existing = conn.execute(
                """
                SELECT last_covered_date, last_seen_publish_at, query_start_date,
                       consecutive_failures, last_failure_date, last_error
                FROM sync_state WHERE institution_id = ?
                """,
                (institution_id,),
            ).fetchone()
            prev_covered = existing["last_covered_date"] if existing else None
            prev_seen = existing["last_seen_publish_at"] if existing else None
            prev_qstart = existing["query_start_date"] if existing else None
            prev_fail = int(existing["consecutive_failures"]) if existing else 0
            prev_fail_date = existing["last_failure_date"] if existing else None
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

            if clear_query_start:
                new_qstart = None
            elif query_start_date:
                new_qstart = min(prev_qstart, query_start_date) if prev_qstart else query_start_date
            else:
                new_qstart = prev_qstart

            failures = 0 if reset_failures else prev_fail
            fail_date = None if reset_failures else prev_fail_date
            err = None if reset_failures else (last_error if last_error is not None else prev_err)

            conn.execute(
                """
                INSERT INTO sync_state(
                  institution_id, account_name, last_covered_date,
                  last_seen_publish_at, query_start_date,
                  consecutive_failures, last_failure_date, last_error, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(institution_id) DO UPDATE SET
                  account_name = excluded.account_name,
                  last_covered_date = excluded.last_covered_date,
                  last_seen_publish_at = excluded.last_seen_publish_at,
                  query_start_date = excluded.query_start_date,
                  consecutive_failures = excluded.consecutive_failures,
                  last_failure_date = excluded.last_failure_date,
                  last_error = excluded.last_error,
                  updated_at = excluded.updated_at
                """,
                (institution_id, account_name, new_covered, new_seen, new_qstart, failures, fail_date, err, now_iso()),
            )

    def record_account_failure(
        self,
        institution_id: str,
        account_name: str,
        error_code: str,
        *,
        failure_date: str | None = None,
        last_covered_date: str | None = None,
        query_start_date: str | None = None,
    ) -> int:
        safe_err = re.sub(r"[^A-Za-z0-9_.:-]+", "_", str(error_code or "E_ERROR"))[:80]
        with self._write_immediate_tx() as conn:
            existing = conn.execute(
                """
                SELECT last_covered_date, last_seen_publish_at, query_start_date,
                       consecutive_failures, last_failure_date
                FROM sync_state WHERE institution_id = ?
                """,
                (institution_id,),
            ).fetchone()
            prev_covered = existing["last_covered_date"] if existing else None
            prev_seen = existing["last_seen_publish_at"] if existing else None
            prev_qstart = existing["query_start_date"] if existing else None
            prev_fail = int(existing["consecutive_failures"]) if existing else 0
            prev_fail_date = existing["last_failure_date"] if existing else None

            if failure_date:
                if prev_fail_date == failure_date:
                    failures = max(1, prev_fail)
                else:
                    failures = prev_fail + 1
                new_fail_date = failure_date
            else:
                failures = prev_fail + 1
                new_fail_date = prev_fail_date

            new_covered = last_covered_date
            if prev_covered and new_covered and new_covered < prev_covered:
                new_covered = prev_covered
            elif new_covered is None:
                new_covered = prev_covered

            if query_start_date:
                new_qstart = min(prev_qstart, query_start_date) if prev_qstart else query_start_date
            else:
                new_qstart = prev_qstart

            conn.execute(
                """
                INSERT INTO sync_state(
                  institution_id, account_name, last_covered_date,
                  last_seen_publish_at, query_start_date,
                  consecutive_failures, last_failure_date, last_error, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(institution_id) DO UPDATE SET
                  account_name = excluded.account_name,
                  last_covered_date = excluded.last_covered_date,
                  query_start_date = excluded.query_start_date,
                  consecutive_failures = excluded.consecutive_failures,
                  last_failure_date = excluded.last_failure_date,
                  last_error = excluded.last_error,
                  updated_at = excluded.updated_at
                """,
                (
                    institution_id,
                    account_name,
                    new_covered,
                    prev_seen,
                    new_qstart,
                    failures,
                    new_fail_date,
                    safe_err,
                    now_iso(),
                ),
            )
            return failures

    def status(self) -> dict[str, Any]:
        if not self.db.exists():
            return {
                "documents": 0,
                "indexed_documents": 0,
                "pending_documents": 0,
                "no_body_documents": 0,
                "pending_image_enqueues": 0,
                "chunks": 0,
                "aliases": 0,
                "earliest_date": None,
                "latest_date": None,
                "model": API_MODEL,
                "dimensions": DIMS,
            }
        with self.connect(write=False) as conn:
            docs, indexed, pending, no_body, pending_img, earliest, latest = conn.execute(
                """
                SELECT
                  COUNT(*),
                  SUM(status = 'indexed'),
                  SUM(status = 'pending_embed'),
                  SUM(status = 'no_body'),
                  SUM(image_enqueue_status = 'pending'),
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
            "no_body_documents": int(no_body or 0),
            "pending_image_enqueues": int(pending_img or 0),
            "chunks": int(chunks or 0),
            "aliases": int(aliases or 0),
            "earliest_date": earliest,
            "latest_date": latest,
            "model": API_MODEL,
            "dimensions": DIMS,
        }
