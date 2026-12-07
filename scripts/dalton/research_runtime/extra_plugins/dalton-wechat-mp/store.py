#!/usr/bin/env python3
"""Isolated SQLite store and two-stage gemini-embedding-2 indexer for dalton-wechat-mp."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import importlib.util
import inspect
import json
import os
import re
import sqlite3
import sys
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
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
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _parse_failure_dates(raw: Any) -> list[str]:
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            items = parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            items = []
    else:
        items = []
    cleaned = sorted({str(x).strip() for x in items if isinstance(x, str) and _DATE_RE.fullmatch(x.strip())})
    return cleaned[-30:]


def compute_consecutive_failure_days(failure_dates: list[str], reference_date: str | None = None) -> int:
    """Count trailing adjacent Shanghai calendar days in failure_dates."""
    dates = _parse_failure_dates(failure_dates)
    if not dates:
        return 0
    date_set = set(dates)
    if reference_date and _DATE_RE.fullmatch(reference_date):
        if reference_date not in date_set:
            return 0
        cur = datetime.strptime(reference_date, "%Y-%m-%d").date()
    else:
        cur = datetime.strptime(dates[-1], "%Y-%m-%d").date()
    streak = 0
    while cur.strftime("%Y-%m-%d") in date_set:
        streak += 1
        cur -= timedelta(days=1)
    return streak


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


def build_image_items(image_urls: list[str] | None) -> list[dict[str, str]] | None:
    if not image_urls:
        return None
    items: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in image_urls:
        url = str(raw or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        items.append(
            {
                "kind": "url",
                "src": url,
                "name": "",
                "locator": f"html:{sha256_text(url)}",
            }
        )
    return items or None


def _call_image_enqueuer(
    image_enqueuer: Callable[..., dict[str, Any] | None],
    *,
    ae_doc_id: str,
    title: str,
    publish_date: str,
    account_name: str,
    image_urls: list[str] | None = None,
) -> dict[str, Any] | None:
    kwargs: dict[str, Any] = {
        "ae_doc_id": ae_doc_id,
        "title": title,
        "publish_date": publish_date,
        "account_name": account_name,
    }
    params = inspect.signature(image_enqueuer).parameters.values()
    if any(p.kind == inspect.Parameter.VAR_KEYWORD or p.name == "image_urls" for p in params):
        kwargs["image_urls"] = image_urls
    return image_enqueuer(**kwargs)


def _default_image_enqueue(
    code_root: Path,
    root: Path,
    *,
    ae_doc_id: str,
    title: str,
    publish_date: str,
    account_name: str,
    image_urls: list[str] | None = None,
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
        items=build_image_items(image_urls),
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
              last_seen_publish_at TEXT,
              failure_dates TEXT NOT NULL DEFAULT '[]',
              consecutive_failures INTEGER NOT NULL DEFAULT 0,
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

            CREATE TABLE IF NOT EXISTS doc_access_failures (
              ae_doc_id TEXT PRIMARY KEY,
              consecutive_count INTEGER NOT NULL DEFAULT 0,
              updated_at TEXT NOT NULL
            );
            """
        )
        doc_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(documents)").fetchall()}
        if "image_enqueue_status" not in doc_cols:
            conn.execute("ALTER TABLE documents ADD COLUMN image_enqueue_status TEXT NOT NULL DEFAULT 'skipped'")
        sync_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(sync_state)").fetchall()}
        if "failure_dates" not in sync_cols:
            conn.execute("ALTER TABLE sync_state ADD COLUMN failure_dates TEXT NOT NULL DEFAULT '[]'")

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
        image_urls: list[str] | None = None,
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
                    image_job = _call_image_enqueuer(
                        image_enqueuer,
                        ae_doc_id=doc_id_str,
                        title=str(title or "").strip() or doc_id_str,
                        publish_date=str(publish_date or "").strip(),
                        account_name=str(account_name or "").strip(),
                        image_urls=image_urls,
                    )
                else:
                    image_job = _default_image_enqueue(
                        self.code_root,
                        self.root,
                        ae_doc_id=doc_id_str,
                        title=str(title or "").strip() or doc_id_str,
                        publish_date=str(publish_date or "").strip(),
                        account_name=str(account_name or "").strip(),
                        image_urls=image_urls,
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

    def record_doc_no_access(self, ae_doc_id: str) -> int:
        """Increment and return consecutive no-access count for a document."""
        doc_id_str = str(ae_doc_id or "").strip()
        if not doc_id_str:
            return 0
        ts = now_iso()
        with self._write_immediate_tx() as conn:
            conn.execute(
                """
                INSERT INTO doc_access_failures(ae_doc_id, consecutive_count, updated_at)
                VALUES(?, 1, ?)
                ON CONFLICT(ae_doc_id) DO UPDATE SET
                  consecutive_count = consecutive_count + 1,
                  updated_at = excluded.updated_at
                """,
                (doc_id_str, ts),
            )
            row = conn.execute(
                "SELECT consecutive_count FROM doc_access_failures WHERE ae_doc_id = ?",
                (doc_id_str,),
            ).fetchone()
            return int(row["consecutive_count"]) if row else 1

    def clear_doc_no_access(self, ae_doc_id: str) -> None:
        """Clear consecutive no-access streak for a document."""
        doc_id_str = str(ae_doc_id or "").strip()
        if not doc_id_str or not self.db.exists():
            return
        with self._write_immediate_tx() as conn:
            conn.execute("DELETE FROM doc_access_failures WHERE ae_doc_id = ?", (doc_id_str,))

    def mark_no_access(
        self,
        *,
        ae_doc_id: str,
        institution_id: str,
        account_name: str,
        title: str,
        publish_date: str,
        published_at: str | None = None,
        source_url: str | None = None,
    ) -> dict[str, Any]:
        """Persist a persistently inaccessible article with status='no_access' so future runs skip it."""
        doc_id_str = str(ae_doc_id or "").strip()
        if not doc_id_str:
            raise ValueError("empty_ae_doc_id")
        ae_alias = f"{AE_PREFIX}{doc_id_str}"
        with self._write_immediate_tx() as conn:
            ae_row = conn.execute(
                "SELECT doc_id FROM aliases WHERE alias_key = ?",
                (ae_alias,),
            ).fetchone()
            if ae_row is not None:
                did = int(ae_row["doc_id"])
                reused = True
            else:
                try:
                    cur = conn.execute(
                        """
                        INSERT INTO documents(
                          ae_doc_id, institution_id, account_name, title,
                          published_at, publish_date, source_url, content_sha256,
                          body, raw_path, status, image_enqueue_status, created_at
                        ) VALUES(?, ?, ?, ?, ?, ?, ?, '', '', NULL, 'no_access', 'skipped', ?)
                        """,
                        (
                            doc_id_str,
                            str(institution_id or "").strip(),
                            str(account_name or "").strip(),
                            str(title or "").strip() or doc_id_str,
                            published_at,
                            str(publish_date or "").strip(),
                            source_url,
                            now_iso(),
                        ),
                    )
                    did = int(cur.lastrowid)
                    conn.execute("INSERT OR IGNORE INTO aliases(alias_key, doc_id) VALUES(?, ?)", (ae_alias, did))
                    reused = False
                except sqlite3.IntegrityError:
                    existing = conn.execute(
                        "SELECT id FROM documents WHERE ae_doc_id = ?",
                        (doc_id_str,),
                    ).fetchone()
                    if existing is None:
                        raise
                    did = int(existing["id"])
                    conn.execute("INSERT OR IGNORE INTO aliases(alias_key, doc_id) VALUES(?, ?)", (ae_alias, did))
                    reused = True
            conn.execute("DELETE FROM doc_access_failures WHERE ae_doc_id = ?", (doc_id_str,))
            doc_row = conn.execute(
                "SELECT ae_doc_id, status FROM documents WHERE id = ?",
                (did,),
            ).fetchone()
        return {
            "ok": True,
            "doc_id_int": did,
            "document_id": f"{DOC_PREFIX}{doc_row['ae_doc_id']}",
            "ae_doc_id": doc_id_str,
            "reused": reused,
            "status": str(doc_row["status"]),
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
                    SELECT id, ae_doc_id, title, publish_date, account_name, raw_path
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
                    SELECT id, ae_doc_id, title, publish_date, account_name, raw_path
                    FROM documents
                    WHERE image_enqueue_status = 'pending'
                    ORDER BY id ASC
                    """
                ).fetchall()

        enqueued = 0
        failed = 0
        for row in rows:
            saved_image_urls: list[str] | None = None
            raw_rel = row["raw_path"]
            if raw_rel:
                raw_file = self.root / str(raw_rel)
                try:
                    raw_obj = json.loads(raw_file.read_text(encoding="utf-8"))
                    if isinstance(raw_obj, dict) and isinstance(raw_obj.get("image_urls"), list):
                        saved_image_urls = [
                            str(u).strip() for u in raw_obj["image_urls"] if isinstance(u, str) and str(u).strip()
                        ]
                except (OSError, json.JSONDecodeError):
                    saved_image_urls = None
            try:
                if image_enqueuer is not None:
                    _call_image_enqueuer(
                        image_enqueuer,
                        ae_doc_id=str(row["ae_doc_id"]),
                        title=str(row["title"]),
                        publish_date=str(row["publish_date"]),
                        account_name=str(row["account_name"]),
                        image_urls=saved_image_urls,
                    )
                else:
                    _default_image_enqueue(
                        self.code_root,
                        self.root,
                        ae_doc_id=str(row["ae_doc_id"]),
                        title=str(row["title"]),
                        publish_date=str(row["publish_date"]),
                        account_name=str(row["account_name"]),
                        image_urls=saved_image_urls,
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
            rows = conn.execute(
                """
                SELECT institution_id, account_name, last_seen_publish_at,
                       failure_dates, consecutive_failures, last_error, updated_at
                FROM sync_state
                """
            ).fetchall()
            out: dict[str, dict[str, Any]] = {}
            for r in rows:
                item = dict(r)
                dates = _parse_failure_dates(item.get("failure_dates"))
                item["failure_dates"] = dates
                item["consecutive_failures"] = compute_consecutive_failure_days(dates)
                out[str(r["institution_id"])] = item
            return out

    def update_sync_state(
        self,
        institution_id: str,
        account_name: str,
        *,
        last_seen_publish_at: str | None = None,
        reset_failures: bool = True,
        last_error: str | None = None,
    ) -> None:
        with self._write_immediate_tx() as conn:
            existing = conn.execute(
                """
                SELECT last_seen_publish_at, failure_dates, last_error
                FROM sync_state WHERE institution_id = ?
                """,
                (institution_id,),
            ).fetchone()
            prev_seen = existing["last_seen_publish_at"] if existing else None
            prev_dates = _parse_failure_dates(existing["failure_dates"]) if existing else []
            prev_err = existing["last_error"] if existing else None

            new_seen = last_seen_publish_at
            if prev_seen and new_seen and new_seen < prev_seen:
                new_seen = prev_seen
            elif new_seen is None:
                new_seen = prev_seen

            new_dates = [] if reset_failures else prev_dates
            failures = 0 if reset_failures else compute_consecutive_failure_days(new_dates)
            err = None if reset_failures else (last_error if last_error is not None else prev_err)

            conn.execute(
                """
                INSERT INTO sync_state(
                  institution_id, account_name, last_seen_publish_at,
                  failure_dates, consecutive_failures, last_error, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(institution_id) DO UPDATE SET
                  account_name = excluded.account_name,
                  last_seen_publish_at = excluded.last_seen_publish_at,
                  failure_dates = excluded.failure_dates,
                  consecutive_failures = excluded.consecutive_failures,
                  last_error = excluded.last_error,
                  updated_at = excluded.updated_at
                """,
                (
                    institution_id,
                    account_name,
                    new_seen,
                    json.dumps(new_dates, ensure_ascii=False),
                    failures,
                    err,
                    now_iso(),
                ),
            )

    def record_account_failure(
        self,
        institution_id: str,
        account_name: str,
        error_code: str,
        *,
        failure_date: str,
    ) -> int:
        safe_err = re.sub(r"[^A-Za-z0-9_.:-]+", "_", str(error_code or "E_OTHER"))[:80]
        day_str = str(failure_date or "").strip()
        if not _DATE_RE.fullmatch(day_str):
            raise ValueError("invalid_failure_date")
        with self._write_immediate_tx() as conn:
            existing = conn.execute(
                """
                SELECT last_seen_publish_at, failure_dates
                FROM sync_state WHERE institution_id = ?
                """,
                (institution_id,),
            ).fetchone()
            prev_seen = existing["last_seen_publish_at"] if existing else None
            prev_dates = _parse_failure_dates(existing["failure_dates"]) if existing else []
            new_dates = _parse_failure_dates([*prev_dates, day_str])
            failures = compute_consecutive_failure_days(new_dates, reference_date=day_str)

            conn.execute(
                """
                INSERT INTO sync_state(
                  institution_id, account_name, last_seen_publish_at,
                  failure_dates, consecutive_failures, last_error, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(institution_id) DO UPDATE SET
                  account_name = excluded.account_name,
                  failure_dates = excluded.failure_dates,
                  consecutive_failures = excluded.consecutive_failures,
                  last_error = excluded.last_error,
                  updated_at = excluded.updated_at
                """,
                (
                    institution_id,
                    account_name,
                    prev_seen,
                    json.dumps(new_dates, ensure_ascii=False),
                    failures,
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
                "no_access_documents": 0,
                "pending_image_enqueues": 0,
                "chunks": 0,
                "aliases": 0,
                "earliest_date": None,
                "latest_date": None,
                "model": API_MODEL,
                "dimensions": DIMS,
            }
        with self.connect(write=False) as conn:
            docs, indexed, pending, no_body, no_access, pending_img, earliest, latest = conn.execute(
                """
                SELECT
                  COUNT(*),
                  SUM(status = 'indexed'),
                  SUM(status = 'pending_embed'),
                  SUM(status = 'no_body'),
                  SUM(status = 'no_access'),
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
            "no_access_documents": int(no_access or 0),
            "pending_image_enqueues": int(pending_img or 0),
            "chunks": int(chunks or 0),
            "aliases": int(aliases or 0),
            "earliest_date": earliest,
            "latest_date": latest,
            "model": API_MODEL,
            "dimensions": DIMS,
        }
