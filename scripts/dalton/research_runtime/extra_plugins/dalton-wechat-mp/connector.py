"""Read-only research-host MCP connector for the ``dalton-wechat-mp`` plugin.

Serves ``search``, ``read`` (``get_document`` alias), and ``list`` directly from
``{DATA_ROOT}/state/wechat-mp/index.sqlite`` in SQLite read-only mode. Never
calls AlphaEngine and never consumes upstream quota.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import sqlite3
from collections.abc import Callable, Mapping
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

ROUTE_ID = "wechat-mp"
SERVER_NAME = "dalton_wechat_mp"
DOC_PREFIX_BARE = "wxmp"
DOC_PREFIX = f"{DOC_PREFIX_BARE}:"
AE_PREFIX = "alphaengine:"

API_MODEL = "gemini-embedding-2"
DIMS = 3072
DEFAULT_MAX_CHARS = 10000
MAX_READ_CHARS = 200000
MAX_LIMIT = 100
SNIPPET_CHARS = 800
_EMBED_BATCH_FETCH = 256
_EXCLUDED_STATUSES = ("excluded", "no_body", "no_access")
_YMD_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_WORD_RE = re.compile(r"[\w.-]+")


class _MissingGeminiKeyError(RuntimeError):
    """Raised internally when GEMINI_API_KEY is not configured."""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_strict_ymd(raw: str) -> str:
    cleaned = str(raw or "").strip()
    if not _YMD_RE.fullmatch(cleaned):
        raise ValueError("date must be a valid YYYY-MM-DD calendar date")
    try:
        parsed = date.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError("date must be a valid YYYY-MM-DD calendar date") from exc
    if parsed.isoformat() != cleaned:
        raise ValueError("date must be a valid YYYY-MM-DD calendar date")
    return cleaned


def _words(query: str) -> list[str]:
    return list(dict.fromkeys(_WORD_RE.findall(str(query or "").casefold())))[:30]


def _keyword_score(text: str, terms: list[str]) -> int:
    if not terms or not text:
        return 0
    low = text.casefold()
    score = 0
    for term in terms:
        if term.isascii():
            if re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", low):
                score += 1
        elif term in low:
            score += 1
    return score


def _make_snippet(body: str, terms: list[str], max_len: int = SNIPPET_CHARS) -> str:
    text = str(body or "")
    if not text or len(text) <= max_len:
        return text
    if terms:
        low = text.casefold()
        first_pos: int | None = None
        for term in terms:
            pos = low.find(term)
            if pos != -1 and (first_pos is None or pos < first_pos):
                first_pos = pos
        if first_pos is not None and first_pos > max_len // 3:
            start = max(0, first_pos - 120)
            return text[start : start + max_len]
    return text[:max_len]


def _page_body(body: str, params: Mapping[str, Any], *, stored_sha: str = "") -> dict[str, Any]:
    raw_offset = params.get("offset", 0)
    raw_max = params.get("max_chars", DEFAULT_MAX_CHARS)
    try:
        offset = int(0 if raw_offset is None else raw_offset)
        max_chars = int(DEFAULT_MAX_CHARS if raw_max is None else raw_max)
    except (TypeError, ValueError) as exc:
        raise ValueError("offset and max_chars must be integers") from exc
    if offset < 0 or offset > len(body):
        raise ValueError("offset 超过已存正文长度")
    if max_chars <= 0:
        raise ValueError("max_chars must be positive")
    max_chars = min(max_chars, MAX_READ_CHARS)
    end_idx = min(len(body), offset + max_chars)
    sha = stored_sha or hashlib.sha256(body.encode("utf-8")).hexdigest()
    return {
        "content": body[offset:end_idx],
        "offset": offset,
        "next_offset": end_idx if end_idx < len(body) else None,
        "total_chars": len(body),
        "truncated": end_idx < len(body),
        "content_sha256": sha,
    }


def _row_metadata(row: sqlite3.Row) -> dict[str, Any]:
    ae_doc_id = str(row["ae_doc_id"])
    doc_id = f"{DOC_PREFIX}{ae_doc_id}"
    canonical_id = f"{AE_PREFIX}{ae_doc_id}"
    account_name = str(row["account_name"] or "").strip()
    publish_date = str(row["publish_date"] or "").strip()
    return {
        "document_id": doc_id,
        "canonical_id": canonical_id,
        "source": ROUTE_ID,
        "original_source": account_name or ROUTE_ID,
        "original_document_id": ae_doc_id,
        "institution_id": str(row["institution_id"] or "").strip(),
        "title": str(row["title"] or doc_id),
        "date": publish_date,
        "publish_date": publish_date,
        "published_at": row["published_at"],
        "date_basis": "AlphaEngine 公众号发布日期（Asia/Shanghai）",
        "indexed_at": row["indexed_at"],
        "url": row["source_url"],
        "evidence_role": "source_document",
        "private": True,
    }


def _make_source(item: Mapping[str, Any]) -> dict[str, Any]:
    doc_id = str(item.get("document_id") or "")
    canonical_id = str(item.get("canonical_id") or doc_id)
    publisher = str(item.get("original_source") or ROUTE_ID)[:120]
    provider = f"{SERVER_NAME}:{publisher}"[:128] if publisher else f"{SERVER_NAME}:{ROUTE_ID}"
    return {
        "document_id": doc_id[:200],
        "identifier": canonical_id[:256],
        "route": ROUTE_ID,
        "source_type": "research_doc",
        "identity": "news",
        "detail": "news",
        "publisher": publisher,
        "provider": provider,
        "title": str(item.get("title") or doc_id)[:300],
        "as_of": str(item.get("date") or item.get("publish_date") or "")[:10],
        "url": item.get("url") if isinstance(item.get("url"), str) else None,
        "private": True,
    }


def _source_status(results: list[Any], warnings: list[str]) -> str:
    if warnings:
        return "partial"
    return "ok" if results else "empty"


def _merge_keyword_and_semantic(
    semantic_results: list[dict[str, Any]],
    keyword_results: list[dict[str, Any]],
    *,
    limit: int,
) -> list[dict[str, Any]]:
    """Fuse semantic and keyword document ranks via RRF (k=60)."""
    rrf_k = 60.0
    fused: dict[str, dict[str, Any]] = {}
    sem_ranked = sorted(
        (it for it in semantic_results if isinstance(it, dict) and it.get("score") is not None),
        key=lambda x: (
            float(x["score"]),
            int(x.get("keyword_hits") or 0),
            str(x.get("date") or ""),
        ),
        reverse=True,
    )
    kw_ranked = sorted(
        (it for it in keyword_results if isinstance(it, dict) and int(it.get("keyword_hits") or 0) > 0),
        key=lambda x: (
            int(x.get("keyword_hits") or 0),
            str(x.get("date") or ""),
        ),
        reverse=True,
    )

    def _doc_key(item: Mapping[str, Any]) -> str:
        return str(item.get("document_id") or item.get("canonical_id") or id(item))

    for arm, items in (("semantic", sem_ranked), ("keyword", kw_ranked)):
        for rank, item in enumerate(items, start=1):
            key = _doc_key(item)
            entry = fused.get(key)
            if entry is None:
                merged_item = dict(item)
                merged_item["matched"] = [arm]
                merged_item["rrf_score"] = 1.0 / (rrf_k + rank)
                fused[key] = merged_item
            else:
                entry["rrf_score"] = float(entry.get("rrf_score") or 0.0) + 1.0 / (rrf_k + rank)
                matched = list(entry.get("matched") or [])
                if arm not in matched:
                    matched.append(arm)
                entry["matched"] = matched
                if entry.get("score") is None and item.get("score") is not None:
                    entry["score"] = item.get("score")
                entry["keyword_hits"] = max(
                    int(entry.get("keyword_hits") or 0),
                    int(item.get("keyword_hits") or 0),
                )
                if not entry.get("snippet") and item.get("snippet"):
                    entry["snippet"] = item.get("snippet")

    ranked = sorted(
        fused.values(),
        key=lambda x: (
            float(x.get("rrf_score") or 0.0),
            float(x["score"]) if x.get("score") is not None else -1.0,
            int(x.get("keyword_hits") or 0),
            str(x.get("date") or ""),
        ),
        reverse=True,
    )
    return ranked[:limit]


class WechatMpConnector:
    """Read-only MCP connector mounted at ``/mcp/wechat-mp`` (``dalton_wechat_mp``)."""

    route_id = ROUTE_ID
    server_name = SERVER_NAME
    required_capabilities: tuple[Any, ...] = ()
    require_all_capabilities = False
    external_readable = True
    label_zh = "公众号文章库"
    label_en = "WeChat Official Accounts"
    description_zh = "已配置投研公众号每日归档全文与向量检索，查产业拆解与买方随笔。"
    description_en = (
        "Archived WeChat Official Account investment research articles "
        "with full-text and vector search."
    )
    document_prefixes = (DOC_PREFIX_BARE,)
    include_in_federated = True

    def __init__(
        self,
        data_root: Path | str,
        *,
        code_root: Path | str | None = None,
        environ: Mapping[str, str] | None = None,
        embed_query_fn: Callable[[str], Any] | None = None,
    ) -> None:
        self.data_root = Path(data_root).expanduser().resolve()
        self.code_root = Path(code_root).expanduser().resolve() if code_root is not None else None
        self.db_path = self.data_root / "state" / ROUTE_ID / "index.sqlite"
        self._environ = dict(environ) if environ else None
        self._embed_query_fn = embed_query_fn

    def list_tools(self) -> list[dict[str, Any]]:
        props = {
            "query": {"type": "string"},
            "document": {"type": "string"},
            "start": {"type": "string"},
            "end": {"type": "string"},
            "limit": {"type": "integer", "default": 10},
            "params": {"type": "object"},
        }
        return [
            {
                "name": "search",
                "description": (
                    "Search local WeChat Official Account research archive "
                    "(hybrid keyword + vector RRF by default; filter by params.sender, start, end)."
                ),
                "inputSchema": {"type": "object", "properties": props, "required": ["query"]},
            },
            {
                "name": "read",
                "description": "Read a wxmp:<doc_id> document with optional params.offset / params.max_chars.",
                "inputSchema": {"type": "object", "properties": props, "required": ["document"]},
            },
            {
                "name": "list",
                "description": "List recent WeChat Official Account articles ordered by publish_date DESC.",
                "inputSchema": {"type": "object", "properties": props},
            },
        ]

    @contextlib.contextmanager
    def _connect_readonly(self):
        conn = sqlite3.connect(self.db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
        conn.execute("PRAGMA query_only=ON")
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def _get_env(self, key: str) -> str:
        if self._environ is not None:
            val = self._environ.get(key)
            if val is not None and str(val).strip():
                return str(val).strip()
        return str(os.environ.get(key) or "").strip()

    def _embed_query(self, query: str) -> Any:
        if self._embed_query_fn is not None:
            return self._embed_query_fn(query)
        api_key = self._get_env("GEMINI_API_KEY")
        if not api_key:
            raise _MissingGeminiKeyError("GEMINI_API_KEY not set")
        from google import genai
        from google.genai import types

        client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=15000))
        result = client.models.embed_content(
            model=API_MODEL,
            contents=query,
            config={"task_type": "RETRIEVAL_QUERY", "output_dimensionality": DIMS},
        )
        return result.embeddings[0].values

    def _build_filters(
        self,
        *,
        start: str | None,
        end: str | None,
        sender: str | None,
        table_alias: str = "",
    ) -> tuple[str, list[Any]]:
        prefix = f"{table_alias}." if table_alias else ""
        placeholders = ",".join("?" for _ in _EXCLUDED_STATUSES)
        clauses: list[str] = [f"{prefix}status NOT IN ({placeholders})"]
        values: list[Any] = list(_EXCLUDED_STATUSES)
        if start:
            clauses.append(f"{prefix}publish_date >= ?")
            values.append(_parse_strict_ymd(start))
        if end:
            clauses.append(f"{prefix}publish_date <= ?")
            values.append(_parse_strict_ymd(end))
        if sender and str(sender).strip():
            clauses.append(f"instr(lower(COALESCE({prefix}account_name, '')), lower(?)) > 0")
            values.append(str(sender).strip())
        return " AND ".join(clauses), values

    def _read_document(self, document: str | None, params: Mapping[str, Any]) -> dict[str, Any]:
        doc_str = str(document or "").strip()
        if not doc_str.startswith(DOC_PREFIX) or not doc_str[len(DOC_PREFIX) :].strip():
            raise ValueError("需要 wxmp:<doc_id>")
        ae_doc_id = doc_str[len(DOC_PREFIX) :].strip()
        if not self.db_path.is_file():
            return {
                "ok": False,
                "status": "not_found",
                "error": "公众号文章库索引不存在",
                "retrieved_at": _now_iso(),
            }
        resolved_via_alias = False
        with self._connect_readonly() as conn:
            row = conn.execute(
                "SELECT * FROM documents WHERE ae_doc_id = ?",
                (ae_doc_id,),
            ).fetchone()
            if row is None:
                row = conn.execute(
                    """
                    SELECT d.*
                    FROM aliases a
                    JOIN documents d ON d.id = a.doc_id
                    WHERE a.alias_key = ?
                    """,
                    (f"{AE_PREFIX}{ae_doc_id}",),
                ).fetchone()
                resolved_via_alias = row is not None
        if row is None or str(row["status"] or "") in _EXCLUDED_STATUSES:
            return {
                "ok": False,
                "status": "not_found",
                "error": f"文档不存在或不可读: {doc_str}",
                "retrieved_at": _now_iso(),
            }
        meta = _row_metadata(row)
        page_fields = _page_body(
            str(row["body"] or ""),
            params,
            stored_sha=str(row["content_sha256"] or ""),
        )
        doc_obj = {**meta, **page_fields}
        source = _make_source(doc_obj)
        if resolved_via_alias:
            source["identifier"] = f"{AE_PREFIX}{ae_doc_id}"[:256]
        return {
            "ok": True,
            "status": "ok",
            "document": doc_obj,
            "warnings": [],
            "_sources": [source],
            "retrieved_at": _now_iso(),
        }

    def _list_documents(
        self,
        *,
        query: str | None,
        start: str | None,
        end: str | None,
        limit: int,
        sender: str | None,
    ) -> dict[str, Any]:
        where, values = self._build_filters(start=start, end=end, sender=sender)
        terms = _words(query or "")
        results: list[dict[str, Any]] = []
        with self._connect_readonly() as conn:
            if not terms:
                rows = conn.execute(
                    f"SELECT * FROM documents WHERE {where} ORDER BY publish_date DESC, id DESC LIMIT ?",
                    [*values, limit],
                ).fetchall()
                for row in rows:
                    meta = _row_metadata(row)
                    results.append(
                        {
                            **meta,
                            "snippet": _make_snippet(str(row["body"] or ""), []),
                            "score": None,
                            "keyword_hits": 0,
                        }
                    )
            else:
                cur = conn.execute(
                    f"SELECT * FROM documents WHERE {where} ORDER BY publish_date DESC, id DESC",
                    values,
                )
                for row in cur:
                    haystack = f"{row['account_name']}\n{row['title']}\n{row['body']}"
                    kw = _keyword_score(haystack, terms)
                    if kw <= 0:
                        continue
                    meta = _row_metadata(row)
                    results.append(
                        {
                            **meta,
                            "snippet": _make_snippet(str(row["body"] or ""), terms),
                            "score": None,
                            "keyword_hits": kw,
                        }
                    )
                    if len(results) >= limit:
                        break

        sources_list = [_make_source(it) for it in results[:50]]
        out: dict[str, Any] = {
            "ok": True,
            "status": "ok" if results else "empty",
            "results": results,
            "result_count": len(results),
            "cursor": None,
            "has_more": False,
            "total_upstream": len(results),
            "returned": len(results),
            "warnings": [],
            "retrieved_at": _now_iso(),
        }
        if sources_list:
            out["_sources"] = sources_list
        return out

    def _search_documents(
        self,
        *,
        query: str,
        start: str | None,
        end: str | None,
        limit: int,
        sender: str | None,
        search_mode: str,
    ) -> dict[str, Any]:
        import numpy as np

        mode = str(search_mode or "hybrid").strip().lower()
        if mode not in ("hybrid", "keyword", "semantic"):
            raise ValueError("search_mode must be one of: hybrid, keyword, semantic")

        terms = _words(query)
        warnings: list[str] = []
        vec: Any = None
        if mode != "keyword":
            try:
                raw_vec = self._embed_query(query)
                arr = np.asarray(raw_vec, dtype=np.float32)
                norm = float(np.linalg.norm(arr))
                if arr.shape != (DIMS,) or not np.isfinite(arr).all() or not norm:
                    raise ValueError("invalid query embedding vector")
                vec = arr / norm
            except _MissingGeminiKeyError:
                vec = None
                warnings.append("未配置 GEMINI_API_KEY，语义检索不可用，已降为关键词检索")
            except (Exception, SystemExit):
                vec = None
                warnings.append("语义检索不可用，已降为关键词检索")

        where_doc, values_doc = self._build_filters(start=start, end=end, sender=sender)
        kw_results: list[dict[str, Any]] = []
        sem_results: list[dict[str, Any]] = []

        with self._connect_readonly() as conn:
            # 1. Keyword arm (always runs in keyword/hybrid mode, or when semantic falls back)
            if mode != "semantic" or vec is None:
                kw_cur = conn.execute(
                    f"SELECT * FROM documents WHERE {where_doc} ORDER BY publish_date DESC, id DESC",
                    values_doc,
                )
                kw_candidates: list[tuple[tuple[int, str, int], dict[str, Any]]] = []
                for row in kw_cur:
                    haystack = f"{row['account_name']}\n{row['title']}\n{row['body']}"
                    kw = _keyword_score(haystack, terms)
                    if kw <= 0:
                        continue
                    meta = _row_metadata(row)
                    item = {
                        **meta,
                        "snippet": _make_snippet(str(row["body"] or ""), terms),
                        "score": None,
                        "keyword_hits": kw,
                    }
                    kw_candidates.append(((kw, meta["date"], int(row["id"])), item))
                kw_candidates.sort(key=lambda pair: pair[0], reverse=True)
                kw_results = [item for _, item in kw_candidates[: max(limit * 3, 50)]]

            # 2. Semantic arm (streamed chunk scan, never loads all BLOBs into memory)
            if vec is not None and mode != "keyword":
                pending_cnt = int(
                    conn.execute(
                        f"""
                        SELECT COUNT(*) FROM documents
                        WHERE {where_doc}
                          AND (status != 'indexed' OR COALESCE(embedding_model, '') != ? OR COALESCE(dimensions, 0) != ?)
                        """,
                        [*values_doc, API_MODEL, DIMS],
                    ).fetchone()[0]
                    or 0
                )
                if pending_cnt > 0:
                    warnings.append("部分公众号文章尚未完成向量化，关键词仍可检索")

                where_join, values_join = self._build_filters(
                    start=start, end=end, sender=sender, table_alias="d"
                )
                expected_bytes = int(vec.size * 4)
                sem_best: dict[int, tuple[float, int]] = {}
                conn.row_factory = None
                sem_cur = conn.execute(
                    f"""
                    SELECT c.doc_id, c.chunk_index, c.embedding
                    FROM chunks c
                    JOIN documents d ON d.id = c.doc_id
                    WHERE {where_join}
                      AND d.status = 'indexed'
                      AND COALESCE(d.embedding_model, '') = ?
                      AND COALESCE(d.dimensions, 0) = ?
                      AND c.embedding IS NOT NULL
                      AND length(c.embedding) = ?
                    """,
                    [*values_join, API_MODEL, DIMS, expected_bytes],
                )
                while True:
                    batch = sem_cur.fetchmany(_EMBED_BATCH_FETCH)
                    if not batch:
                        break
                    for doc_id_int, chunk_idx, emb_blob in batch:
                        stored = np.frombuffer(emb_blob, dtype=np.float32)
                        if stored.shape != vec.shape:
                            continue
                        snorm = float(np.linalg.norm(stored))
                        if not snorm or not np.isfinite(snorm):
                            continue
                        sim = float(np.dot(vec, stored) / snorm)
                        did = int(doc_id_int)
                        cidx = int(chunk_idx)
                        prev = sem_best.get(did)
                        if prev is None or sim > prev[0] or (sim == prev[0] and cidx < prev[1]):
                            sem_best[did] = (sim, cidx)
                conn.row_factory = sqlite3.Row

                top_sem = sorted(
                    sem_best.items(),
                    key=lambda kv: (kv[1][0], -kv[1][1]),
                    reverse=True,
                )[: max(limit * 3, 50)]
                if top_sem:
                    top_doc_ids = [did for did, _ in top_sem]
                    id_ph = ",".join("?" for _ in top_doc_ids)
                    docs_by_id = {
                        int(r["id"]): r
                        for r in conn.execute(
                            f"SELECT * FROM documents WHERE id IN ({id_ph})",
                            top_doc_ids,
                        ).fetchall()
                    }
                    chunk_text_by_key: dict[tuple[int, int], str] = {}
                    for did, (_sim, cidx) in top_sem:
                        ch_row = conn.execute(
                            "SELECT content FROM chunks WHERE doc_id = ? AND chunk_index = ?",
                            (did, cidx),
                        ).fetchone()
                        if ch_row is not None:
                            chunk_text_by_key[(did, cidx)] = str(ch_row["content"] or "")
                    for did, (sim, cidx) in top_sem:
                        row = docs_by_id.get(did)
                        if row is None:
                            continue
                        meta = _row_metadata(row)
                        haystack = f"{row['account_name']}\n{row['title']}\n{row['body']}"
                        kw = _keyword_score(haystack, terms)
                        best_chunk = chunk_text_by_key.get((did, cidx)) or str(row["body"] or "")
                        sem_results.append(
                            {
                                **meta,
                                "snippet": best_chunk[:SNIPPET_CHARS],
                                "score": round(sim, 6),
                                "keyword_hits": kw,
                            }
                        )

        if vec is None or mode == "keyword":
            final_results = kw_results[:limit]
        elif mode == "semantic":
            final_results = sorted(
                sem_results,
                key=lambda x: (
                    float(x["score"]) if x.get("score") is not None else -1.0,
                    int(x.get("keyword_hits") or 0),
                    str(x.get("date") or ""),
                ),
                reverse=True,
            )[:limit]
        else:
            final_results = _merge_keyword_and_semantic(sem_results, kw_results, limit=limit)

        warnings = list(dict.fromkeys(warnings))
        sources_list = [_make_source(it) for it in final_results[:50]]
        out: dict[str, Any] = {
            "ok": True,
            "status": _source_status(final_results, warnings),
            "results": final_results,
            "result_count": len(final_results),
            "cursor": None,
            "has_more": False,
            "total_upstream": len(final_results),
            "returned": len(final_results),
            "warnings": warnings,
            "retrieved_at": _now_iso(),
        }
        if sources_list:
            out["_sources"] = sources_list
        return out

    def query(
        self,
        op: str,
        *,
        query: str | None = None,
        document: str | None = None,
        start: str | None = None,
        end: str | None = None,
        limit: int = 10,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        p = dict(params or {})
        norm_op = "read" if op in ("read", "get_document") else str(op or "").strip().lower()
        if norm_op == "read":
            return self._read_document(document, p)
        if norm_op not in ("search", "list"):
            return {"ok": False, "status": "error", "error": f"Unknown tool: {op}"}
        capped = max(1, min(MAX_LIMIT, int(limit or 10)))
        sender = str(p.get("sender") or "").strip() or None
        if not self.db_path.is_file():
            if start:
                _parse_strict_ymd(start)
            if end:
                _parse_strict_ymd(end)
            if norm_op == "list":
                return {
                    "ok": False,
                    "status": "source_missing",
                    "error": "公众号文章库索引不存在",
                    "results": [],
                    "result_count": 0,
                    "cursor": None,
                    "has_more": False,
                    "total_upstream": 0,
                    "returned": 0,
                    "warnings": [],
                    "retrieved_at": _now_iso(),
                }
            return {
                "ok": True,
                "status": "empty",
                "results": [],
                "result_count": 0,
                "cursor": None,
                "has_more": False,
                "total_upstream": 0,
                "returned": 0,
                "warnings": [],
                "retrieved_at": _now_iso(),
            }
        if norm_op == "list":
            return self._list_documents(
                query=query,
                start=start,
                end=end,
                limit=capped,
                sender=sender,
            )
        q_str = str(query or "").strip()
        if not q_str:
            return {"ok": False, "status": "bad_request", "error": "search requires query"}
        search_mode = str(p.get("search_mode") or "hybrid").strip().lower()
        return self._search_documents(
            query=q_str,
            start=start,
            end=end,
            limit=capped,
            sender=sender,
            search_mode=search_mode,
        )

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        active_caps: frozenset[Any],
        caller_key: str = "anonymous",
    ) -> dict[str, Any]:
        _ = (active_caps, caller_key)
        params = dict(arguments.get("params") or {})
        for key in ("sender", "search_mode", "offset", "max_chars"):
            if key in arguments and arguments[key] is not None and key not in params:
                params[key] = arguments[key]
        op = "read" if tool_name in ("read", "get_document") else tool_name
        try:
            return await asyncio.to_thread(
                self.query,
                op,
                query=arguments.get("query") or arguments.get("ticker"),
                document=arguments.get("document"),
                start=arguments.get("start"),
                end=arguments.get("end"),
                limit=int(arguments.get("limit") or 10),
                params=params,
            )
        except Exception as exc:
            return {"ok": False, "status": "error", "error": str(exc)}


def register(registry: Any, config: Any) -> None:
    """Register ``dalton-wechat-mp`` dedicated route, federated leg, and ``wxmp:`` reader."""
    data_root = Path(config.data_root)
    code_root = getattr(config, "code_root", None)
    cfg_env = getattr(config, "environ", None)
    conn = WechatMpConnector(
        data_root,
        code_root=code_root,
        environ=(cfg_env if cfg_env else None),
    )
    registry.register_connector(conn)

    async def _search(
        query: str,
        start: str | None,
        end: str | None,
        limit: int,
        params: dict[str, Any],
        _caller: str,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            conn.query,
            "search",
            query=query,
            start=start,
            end=end,
            limit=limit,
            params=params,
        )

    async def _list(
        query: str,
        start: str | None,
        end: str | None,
        limit: int,
        params: dict[str, Any],
        _caller: str,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            conn.query,
            "list",
            query=query or None,
            start=start,
            end=end,
            limit=limit,
            params=params,
        )

    async def _read(document: str, params: dict[str, Any]) -> dict[str, Any]:
        return await asyncio.to_thread(
            conn.query,
            "read",
            document=document,
            params=params,
        )

    registry.register_federated_source(
        ROUTE_ID,
        None,
        search_fn=_search,
        list_fn=_list,
        allowed_params=frozenset({"sender", "search_mode"}),
        prefixes=(DOC_PREFIX_BARE,),
        top_level_block=False,
        fuse_local=True,
        provenance_identity="news",
        external_readable=True,
    )
    registry.register_prefix_reader(
        DOC_PREFIX_BARE,
        None,
        _read,
        source_id=ROUTE_ID,
    )
