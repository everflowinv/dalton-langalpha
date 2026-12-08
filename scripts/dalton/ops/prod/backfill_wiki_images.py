#!/usr/bin/env python3
"""Backfill missing `company-wiki` image queue jobs for PDF/DOCX wiki documents.

Dry-run by default: lists eligible documents without modifying the queue.
Pass `--apply` to enqueue missing jobs (does not process/drain them).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[4]
_SCRIPTS_DIR = _REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "scripts"
_SUPPORTED_SUFFIXES: frozenset[str] = frozenset({".pdf", ".docx"})
DEFAULT_SINCE = "2026-11-28"


def _load_research_images() -> Any:
    scripts_dir = str(_SCRIPTS_DIR)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import research_images

    return research_images


def resolve_default_data_root() -> Path:
    raw = os.environ.get("DALTON_RESEARCH_HOME", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return (Path.home() / "Library" / "Application Support" / "Everflow" / "research").resolve()


def _parse_iso_utc(raw: str) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        text = f"{text}T00:00:00+00:00"
    elif text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_frontmatter(md_path: Path) -> dict[str, str]:
    if not md_path.is_file():
        return {}
    try:
        with md_path.open("r", encoding="utf-8", errors="replace") as fh:
            first = fh.readline()
            if first.strip() != "---":
                return {}
            meta: dict[str, str] = {}
            for _ in range(40):
                line = fh.readline()
                if not line:
                    break
                stripped = line.strip()
                if stripped == "---":
                    return meta
                if ":" in stripped:
                    key, val = stripped.split(":", 1)
                    meta[key.strip()] = val.strip()
    except OSError:
        return {}
    return {}


def _resolve_original_file(
    *,
    data_root: Path,
    wiki_root: Path,
    frontmatter: dict[str, str],
) -> Path | None:
    fm_orig = str(frontmatter.get("original_file") or "").strip()
    if not fm_orig:
        return None
    cand = (data_root / fm_orig).resolve()
    if (
        cand.is_relative_to(wiki_root)
        and cand.is_file()
        and cand.suffix.lower() in _SUPPORTED_SUFFIXES
    ):
        return cand
    return None


def _existing_wiki_queue_doc_keys(queue_dir: Path) -> set[str]:
    existing: set[str] = set()
    if not queue_dir.is_dir():
        return existing
    for qfile in queue_dir.glob("*.json"):
        try:
            job = json.loads(qfile.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(job, dict) and job.get("source") == "company-wiki":
            doc_key = str(job.get("doc_key") or "").strip()
            if doc_key:
                existing.add(doc_key)
    return existing


def _parse_tags(raw_tags: Any, content_type: str) -> list[str]:
    if isinstance(raw_tags, str) and raw_tags.strip():
        try:
            parsed = json.loads(raw_tags)
            if isinstance(parsed, list):
                return [str(t) for t in parsed if str(t).strip()]
        except json.JSONDecodeError:
            pass
    return [content_type] if content_type else []


def find_missing_wiki_image_candidates(
    data_root: Path | str,
    *,
    since: str = DEFAULT_SINCE,
) -> list[dict[str, Any]]:
    """Return wiki PDF/DOCX documents ingested at/after `since` that lack a `company-wiki` image queue job."""
    since_dt = _parse_iso_utc(since)
    if since_dt is None:
        raise ValueError(f"Invalid --since value: {since!r}")

    root = Path(data_root).expanduser().resolve()
    wiki_root = (root / "wiki").resolve()
    wiki_db = wiki_root / "vectors.db"
    if not wiki_db.is_file():
        raise FileNotFoundError(f"Wiki database not found: {wiki_db}")

    ri = _load_research_images()
    queue_dir = root / "state" / "research-images" / "queue"
    existing_doc_keys = _existing_wiki_queue_doc_keys(queue_dir)

    conn = sqlite3.connect(wiki_db.resolve().as_uri() + "?mode=ro", uri=True, timeout=20)
    conn.execute("PRAGMA query_only=ON")
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, category_type, category_name, content_type, date, filename, filepath, created_at, tags "
            "FROM documents ORDER BY id"
        ).fetchall()
    finally:
        conn.close()

    candidates: list[dict[str, Any]] = []
    for row in rows:
        created_at = str(row["created_at"] or "")
        created_dt = _parse_iso_utc(created_at)
        if created_dt is None or created_dt < since_dt:
            continue

        doc_id = f"wiki:{row['id']}"
        job_key = ri.sha(f"company-wiki\0{doc_id}".encode())
        if doc_id in existing_doc_keys or (queue_dir / f"{job_key}.json").exists():
            continue

        md_path = (root / str(row["filepath"] or "")).resolve()
        if not md_path.is_relative_to(wiki_root):
            continue
        frontmatter = _parse_frontmatter(md_path)
        original_path = _resolve_original_file(
            data_root=root,
            wiki_root=wiki_root,
            frontmatter=frontmatter,
        )
        if original_path is None:
            continue

        cat_type = str(row["category_type"] or "").strip().lower()
        cat_name = str(row["category_name"] or "").strip()
        content_type = str(row["content_type"] or "").strip()
        original_source = str(frontmatter.get("source") or "").strip() or "company-wiki"
        metadata = {
            "title": str(row["filename"] or ""),
            "date": str(row["date"] or ""),
            "parent_document_id": doc_id,
            "original_source": original_source,
            "company": cat_name if cat_type == "company" else None,
            "sector": cat_name if cat_type == "sector" else None,
            "tags": _parse_tags(row["tags"], content_type),
        }
        candidates.append(
            {
                "doc_id": doc_id,
                "created_at": created_at,
                "original_path": str(original_path),
                "metadata": metadata,
            }
        )
    return candidates


def backfill_wiki_images(
    data_root: Path | str,
    *,
    since: str = DEFAULT_SINCE,
    apply: bool = False,
) -> dict[str, Any]:
    """List (default dry-run) or enqueue (`apply=True`) missing `company-wiki` image jobs."""
    root = Path(data_root).expanduser().resolve()
    candidates = find_missing_wiki_image_candidates(root, since=since)
    enqueued: list[dict[str, Any]] = []
    if apply:
        ri = _load_research_images()
        for item in candidates:
            res = ri.enqueue(
                "company-wiki",
                item["doc_id"],
                "file",
                {"path": item["original_path"]},
                item["metadata"],
                root=root,
            )
            enqueued.append({**item, "queue_result": res})
    return {
        "mode": "apply" if apply else "dry-run",
        "data_root": str(root),
        "since": since,
        "candidates": candidates,
        "enqueued_count": len(enqueued),
        "enqueued": enqueued,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Backfill missing company-wiki image queue jobs for PDF/DOCX documents."
    )
    parser.add_argument(
        "--since",
        default=DEFAULT_SINCE,
        help=f"Include documents with created_at >= SINCE (YYYY-MM-DD or ISO UTC; default: {DEFAULT_SINCE})",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Actually enqueue missing jobs (default is dry-run, list only)",
    )
    parser.add_argument(
        "--data-root",
        default=None,
        help="Research data root (default: DALTON_RESEARCH_HOME or Everflow default)",
    )
    args = parser.parse_args(argv)

    data_root = (
        Path(args.data_root).expanduser().resolve()
        if args.data_root
        else resolve_default_data_root()
    )
    try:
        summary = backfill_wiki_images(data_root, since=args.since, apply=args.apply)
    except (ValueError, FileNotFoundError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    for item in summary["candidates"]:
        prefix = "[ENQUEUED]" if args.apply else "[DRY-RUN]"
        print(f"{prefix} {item['doc_id']} {item['created_at']} {item['original_path']}")
    print(
        f"mode={summary['mode']} since={summary['since']} "
        f"candidates={len(summary['candidates'])} enqueued={summary['enqueued_count']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
