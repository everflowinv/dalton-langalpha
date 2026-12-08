"""Resolve workspace file paths explicitly linked in a shared conversation thread.

When an organization-audience ("Internal only") shared thread grants ``allow_files``,
visitors may only list, read, serve, or download workspace files that are linked in
the thread's messages (``__wsref__/<workspace_id>/<path>`` links as well as
owner-view clickable workspace file links). All other workspace files stay hidden
and answer 404.

Links are resolved dynamically from the thread's messages on each access so links
added in later turns become reachable automatically while file bytes remain live.
"""

from __future__ import annotations

import json
import logging
import posixpath
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote

from psycopg.rows import dict_row

from src.server.app.workspace_files._shared import previous_roots_of
from src.server.app.workspace_files.file_refs import clean_path
from src.server.services.share_audience import ORGANIZATION, thread_audience
from src.server.services.thread_output import (
    _BARE_DOMAIN_RE,
    _CODE_RE,
    _SCHEME_RE,
    _SEP_RE,
    _WSREF_PREFIX,
    _split_location,
)
from src.server.services.workspace_files import previous_dir_names_of

logger = logging.getLogger(__name__)

# Hidden system/context XML blocks injected into queries that are not user/assistant links.
_HIDDEN_CONTEXT_BLOCK_RE = re.compile(
    r"<\s*(?:system-reminder|file-comments)\b[^>]*>[\s\S]*?(?:<\s*/\s*(?:system-reminder|file-comments)\s*>|$)",
    re.IGNORECASE,
)

# Backtick-wrapped single markdown link/image (matches web normalizeFileRefs Step 1).
_BACKTICK_LINK_RE = re.compile(
    r"(?<!`)`(!?\[[^\]\n`]{0,512}\]\((?:<[^>\n`]+>|[^)\n`]+)\))`(?!`)"
)

# Markdown link or image (including clickable image links `[![img](a.png)](b.md)`).
_DEST = r"<[^<>\n]+>|(?:[^()<>\n]|\([^()<>\n]*\))+?"
_TITLE = r"""(?:(?:(?<![ \t])|(?<=\]\([ \t]))[ \t]+(?:"[^"\n]*"|'[^'\n]*'|\([^()\n]*\)))?"""
_LABEL = r"[^\]\n]{0,512}"
_MD_LINK_OR_CLICKABLE_IMAGE_RE = re.compile(
    r"(!?)\[(?:!\[(?:" + _LABEL + r")\]\(\s*(" + _DEST + r")" + _TITLE + r"\s*\))?"
    + _LABEL
    + r"\]\(\s*("
    + _DEST
    + r")"
    + _TITLE
    + r"\s*\)"
)

# HTML anchor/image attributes outside code blocks.
_HTML_LINK_ATTR_RE = re.compile(
    r"""<\s*(?:a\b[^>]*?\bhref|img\b[^>]*?\bsrc)\s*=\s*(?:"([^"\n]+)"|'([^'\n]+)')""",
    re.IGNORECASE,
)

# Bare `__wsref__/<workspace_id>/<path>` reference (including in inline code spans).
_BARE_WSREF_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])/?__wsref__/([A-Za-z0-9][A-Za-z0-9_-]{0,127})/([^\s<>\"'`)\]}（）「」『』【】，《》。；：！？]+)"
)

_WSREF_DEST_RE = re.compile(
    r"^/?__wsref__/([A-Za-z0-9][A-Za-z0-9_-]{0,127})/(.+)$"
)

_EXTERNAL_SCHEME_RE = re.compile(
    r"^(?:https?|mailto|tel|ftp|data|blob|javascript|vbscript):",
    re.IGNORECASE,
)

_VIRTUAL_ABS_EXT_RE = re.compile(r"\.[A-Za-z0-9]{1,8}$")

_NON_WORKSPACE_ABS_PREFIXES: tuple[str, ...] = (
    "//",
    "/api/",
    "/etc/",
    "/usr/",
    "/var/",
    "/tmp/",
    "/home/",
    "/Users/",
    "/mnt/",
)

_TRAILING_BARE_PUNCT = ".,;:!?'\"`)]}"

_SKIP_QUERY_TYPES: frozenset[str] = frozenset({"system", "notification"})


def _strip_trailing_bare_punct(token: str) -> str:
    core = token
    while core:
        ch = core[-1]
        if ch in ".,;:!?'\"":
            core = core[:-1]
        elif ch == ")" and core.count("(") < core.count(")"):
            core = core[:-1]
        elif ch == "]" and core.count("[") < core.count("]"):
            core = core[:-1]
        else:
            break
    return core


def _finalize_cleaned_path(cleaned: str | None) -> str | None:
    if not cleaned:
        return None
    canonical = posixpath.normpath(cleaned)
    if (
        not canonical
        or canonical in (".", "..")
        or canonical.startswith(("/", "../"))
        or "\x00" in canonical
    ):
        return None
    return canonical


def _normalize_referenced_path(
    raw_dest: str,
    *,
    workspace_id: str,
    work_dir: str,
    previous_dir_names: Sequence[str] = (),
    previous_roots: Sequence[str] = (),
) -> str | None:
    """Normalize a single link destination to a canonical workspace-relative file path.

    Returns ``None`` for external URLs, cross-workspace ``__wsref__`` links pointing
    to another workspace, directories (trailing ``/``), app routes, or traversal paths.
    """
    if not raw_dest:
        return None
    dest = raw_dest.strip()
    if dest.startswith("<") and dest.endswith(">"):
        dest = dest[1:-1].strip()
    if not dest or "\x00" in dest:
        return None

    dest = dest.replace("\\", "/")

    # 1. Explicit `__wsref__/<wid>/<path>` reference (must match this workspace)
    ws_match = _WSREF_DEST_RE.match(dest)
    if ws_match:
        ref_wid, inner = ws_match.group(1), ws_match.group(2)
        if not workspace_id or ref_wid.casefold() != workspace_id.casefold():
            return None
        path_part, _ = _split_location(inner)
        if not path_part or path_part.endswith("/"):
            return None
        if ".." in _SEP_RE.split(path_part):
            return None
        is_file_url = path_part[:7].lower() == "file://"
        decoded = path_part if is_file_url else unquote(path_part)
        if not decoded or decoded.endswith("/") or "\x00" in decoded or ".." in decoded.split("/"):
            return None
        cleaned = clean_path(
            decoded, work_dir, previous_dir_names, previous_roots=previous_roots
        )
        return _finalize_cleaned_path(cleaned)

    # 2. Owner-view clickable workspace file links (relative or workspace/sandbox-rooted)
    if (
        dest.startswith(("#", "?", "//"))
        or _EXTERNAL_SCHEME_RE.match(dest)
        or _BARE_DOMAIN_RE.match(dest)
    ):
        return None

    # Allow `file://` URLs (sandbox root links), reject other explicit `scheme://` URLs
    if "://" in dest and dest[:7].lower() != "file://":
        return None

    path_part, _ = _split_location(dest)
    if not path_part or path_part.endswith("/"):
        return None

    is_file_url = path_part[:7].lower() == "file://"
    if not is_file_url and _SCHEME_RE.match(path_part):
        return None

    if ".." in _SEP_RE.split(path_part):
        return None

    decoded = path_part if is_file_url else unquote(path_part)
    if not decoded or decoded.endswith("/") or "\x00" in decoded or ".." in decoded.split("/"):
        return None

    cleaned = clean_path(
        decoded, work_dir, previous_dir_names, previous_roots=previous_roots
    )
    if cleaned is not None:
        return _finalize_cleaned_path(cleaned)

    # Virtual-absolute owner link (e.g. `[report](/results/report.md)`), matching
    # `web/src/pages/ChatAgent/utils/filePaths.ts` (root-absolute with extension).
    if (
        decoded.startswith("/")
        and not decoded.startswith(_NON_WORKSPACE_ABS_PREFIXES)
        and _VIRTUAL_ABS_EXT_RE.search(decoded)
    ):
        cleaned = clean_path(
            decoded[1:], work_dir, previous_dir_names, previous_roots=previous_roots
        )
        return _finalize_cleaned_path(cleaned)

    return None


def _extract_prose_links(prose: str) -> list[str]:
    found: list[str] = []

    def _consume_md(m: re.Match[str]) -> str:
        if m.group(2):
            found.append(m.group(2))
        if m.group(3):
            found.append(m.group(3))
        return " "

    def _consume_html(m: re.Match[str]) -> str:
        href = m.group(1) or m.group(2)
        if href:
            found.append(href)
        return " "

    remainder = _MD_LINK_OR_CLICKABLE_IMAGE_RE.sub(_consume_md, prose)
    remainder = _HTML_LINK_ATTR_RE.sub(_consume_html, remainder)
    for m in _BARE_WSREF_RE.finditer(remainder):
        wid, rest = m.group(1), _strip_trailing_bare_punct(m.group(2))
        if rest:
            found.append(f"{_WSREF_PREFIX}/{wid}/{rest}")
    return found


def extract_referenced_files_from_text(
    text: str,
    *,
    workspace_id: str,
    work_dir: str,
    previous_dir_names: Sequence[str] = (),
    previous_roots: Sequence[str] = (),
) -> set[str]:
    """Extract canonical workspace-relative file paths linked in ``text``."""
    if not text or not isinstance(text, str):
        return set()

    cleaned_text = _HIDDEN_CONTEXT_BLOCK_RE.sub("", text)
    if not cleaned_text.strip():
        return set()

    raw_candidates: list[str] = []

    def _process_prose(segment: str) -> None:
        if not segment:
            return
        unwrapped = _BACKTICK_LINK_RE.sub(r"\1", segment)
        raw_candidates.extend(_extract_prose_links(unwrapped))

    last = 0
    for m in _CODE_RE.finditer(cleaned_text):
        _process_prose(cleaned_text[last : m.start()])
        code_span = m.group(0)
        # Single-backtick inline code spans may hold a backtick-wrapped link or a bare `__wsref__`
        # (matching `normalizeFileRefs.ts` Step 1 and `Markdown.tsx` inline fallback).
        if m.group("fence") is None:
            unwrapped = _BACKTICK_LINK_RE.sub(r"\1", code_span)
            if unwrapped != code_span:
                raw_candidates.extend(_extract_prose_links(unwrapped))
            else:
                for ws_m in _BARE_WSREF_RE.finditer(code_span):
                    wid, rest = ws_m.group(1), _strip_trailing_bare_punct(ws_m.group(2))
                    if rest:
                        raw_candidates.append(f"{_WSREF_PREFIX}/{wid}/{rest}")
        last = m.end()
    _process_prose(cleaned_text[last:])

    allowed: set[str] = set()
    for raw in raw_candidates:
        norm = _normalize_referenced_path(
            raw,
            workspace_id=workspace_id,
            work_dir=work_dir,
            previous_dir_names=previous_dir_names,
            previous_roots=previous_roots,
        )
        if norm:
            allowed.add(norm)
    return allowed


def extract_message_texts_from_events(events: Iterable[tuple[str, Mapping[str, Any]]]) -> list[str]:
    """Assemble message texts from replay ``(event, data)`` pairs.

    Concatenates ``message_chunk`` text fragments per ``(agent, message_id)`` so links
    split across chunks stay intact. Skips reasoning and tool-call payloads.
    """
    texts: list[str] = []
    chunk_buffers: dict[tuple[str, str], list[str]] = {}
    chunk_order: list[tuple[str, str]] = []

    for event, data in events:
        if not isinstance(data, Mapping):
            continue
        if event in ("user_message", "steering_delivered"):
            content = data.get("content")
            if isinstance(content, str) and content:
                texts.append(content)
        elif event == "message_chunk":
            ctype = str(data.get("content_type") or "text").lower()
            if ctype not in ("", "text"):
                continue
            content = data.get("content")
            if not isinstance(content, str) or not content:
                continue
            agent = str(data.get("agent") or "main")
            msg_id = str(data.get("id") or data.get("message_id") or "")
            key = (agent, msg_id)
            if key not in chunk_buffers:
                chunk_buffers[key] = []
                chunk_order.append(key)
            chunk_buffers[key].append(content)

    for key in chunk_order:
        joined = "".join(chunk_buffers[key])
        if joined:
            texts.append(joined)
    return texts


def _events_from_lines_blob(lines_blob: str) -> list[tuple[str, Mapping[str, Any]]]:
    from src.server.services.history.replay import lines as replay_lines

    out: list[tuple[str, Mapping[str, Any]]] = []
    try:
        decoded = replay_lines.decode(lines_blob)
    except Exception:
        logger.debug("Failed decoding turn_slices.lines for referenced-file scan", exc_info=True)
        return out
    for ln in decoded:
        if ln.event not in ("user_message", "steering_delivered", "message_chunk"):
            continue
        try:
            data = json.loads(ln.data_json)
        except Exception:
            continue
        if isinstance(data, Mapping):
            out.append((ln.event, data))
    return out


@dataclass(frozen=True)
class _ThreadSegment:
    """Inclusive turn range to scan on one thread (current thread or fork ancestor)."""

    thread_id: str
    min_turn: int | None = None
    max_turn: int | None = None
    borrowed: Any = None
    run_horizon: int | None = None
    response_id: str | None = None
    kept: bool = True

    @property
    def is_bounded(self) -> bool:
        return self.min_turn is not None or self.max_turn is not None

    def includes_turn(self, turn_index: Any) -> bool:
        """Unified turn-range predicate shared across sliced and unsliced reads."""
        if not self.is_bounded:
            return True
        if not isinstance(turn_index, int) or isinstance(turn_index, bool):
            return False
        if self.min_turn is not None and turn_index < self.min_turn:
            return False
        if self.max_turn is not None and turn_index > self.max_turn:
            return False
        return True

    def includes_run(self, run_seq: Any) -> bool:
        """Enforce borrowed ancestor ``run_horizon`` when present."""
        if self.run_horizon is None:
            return True
        if not isinstance(run_seq, int) or isinstance(run_seq, bool):
            return False
        return run_seq <= self.run_horizon


def _parse_fork_ancestors(fork_raw: Any) -> tuple[list[_ThreadSegment], str | None]:
    if not fork_raw:
        return [], None
    try:
        from src.server.services.forks.model import ForkLineage

        lineage = ForkLineage.parse(fork_raw)
    except Exception:
        return [], None
    out: list[_ThreadSegment] = []
    fork_by = str(lineage.by).strip() if lineage is not None and getattr(lineage, "by", None) else None
    if lineage is not None and lineage.borrow is not None and lineage.borrow.ancestors:
        for anc in lineage.borrow.ancestors:
            anc_id = str(getattr(anc, "thread_id", "") or "").strip()
            first_turn = getattr(anc, "first_turn", None)
            through_turn = getattr(anc, "through_turn", None)
            run_horizon = getattr(anc, "run_horizon", None)
            response_id = str(getattr(anc, "response_id", "") or "").strip() or None
            if anc_id:
                out.append(
                    _ThreadSegment(
                        thread_id=anc_id,
                        min_turn=first_turn if isinstance(first_turn, int) and not isinstance(first_turn, bool) else None,
                        max_turn=through_turn if isinstance(through_turn, int) and not isinstance(through_turn, bool) else None,
                        borrowed=anc,
                        run_horizon=run_horizon if isinstance(run_horizon, int) and not isinstance(run_horizon, bool) else None,
                        response_id=response_id,
                    )
                )
    return out, fork_by


def _fork_segments(thread: Mapping[str, Any]) -> tuple[list[_ThreadSegment], bool, str | None]:
    """Return ``([_ThreadSegment, ...], needs_db_fork_lookup, fork_viewer)``."""
    thread_id = str(thread.get("conversation_thread_id") or "").strip()
    if not thread_id:
        return [], False, None
    fallback_viewer = (
        str(
            thread.get("owner_id")
            or thread.get("user_id")
            or thread.get("owner_user_id")
            or thread.get("workspace_owner_id")
            or ""
        ).strip()
        or None
    )
    segments: list[_ThreadSegment] = [_ThreadSegment(thread_id=thread_id)]
    has_meta = "metadata" in thread or "fork" in thread
    if not has_meta:
        return segments, True, fallback_viewer
    meta = thread.get("metadata")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except Exception:
            meta = None
    fork_raw = meta.get("fork") if isinstance(meta, Mapping) else thread.get("fork")
    ancestors, fork_by = _parse_fork_ancestors(fork_raw)
    segments.extend(ancestors)
    return segments, False, (fork_by or fallback_viewer)


async def _is_borrowed_segment_readable(
    thread_id: str, viewer: str | None, *, conn: Any = None
) -> bool:
    """Match ``borrowed._BorrowedRead._readable`` so unreadable ancestors contribute no files."""
    if not viewer:
        return False
    from src.dalton.sharing import check_borrowed_thread_readable
    from src.server.services.shared_workspaces.access import thread_access

    return await (
        check_borrowed_thread_readable(
            thread_id, viewer, upstream_access=thread_access, conn=conn
        )
        if conn is not None
        else check_borrowed_thread_readable(
            thread_id, viewer, upstream_access=thread_access
        )
    )


async def _resolve_borrowed_segment(
    segment: _ThreadSegment,
    *,
    viewer: str | None,
    with_rows: bool = False,
    conn: Any = None,
) -> tuple[_ThreadSegment | None, Any]:
    """Reuse fork replay's ``segments.read_segment`` boundary rule for a borrowed ancestor.

    Only admits turns up to ``state.shown_through`` (stopping before the first turn
    rewritten past ``run_horizon`` or whose ending ``response_id`` no longer stands).
    """
    if segment.borrowed is None:
        return segment, None
    from src.server.services.forks.segments import read_segment

    readable = await (
        _is_borrowed_segment_readable(segment.thread_id, viewer, conn=conn)
        if conn is not None
        else _is_borrowed_segment_readable(segment.thread_id, viewer)
    )
    state, seg_rows = await (
        read_segment(
            segment.borrowed, readable=readable, with_rows=with_rows, conn=conn
        )
        if conn is not None
        else read_segment(
            segment.borrowed, readable=readable, with_rows=with_rows
        )
    )
    shown_through = state.shown_through
    if shown_through is None or shown_through < segment.borrowed.first_turn:
        return None, None
    upper = min(segment.borrowed.through_turn, shown_through)
    effective = _ThreadSegment(
        thread_id=segment.thread_id,
        min_turn=segment.borrowed.first_turn,
        max_turn=upper,
        borrowed=segment.borrowed,
        run_horizon=segment.borrowed.run_horizon,
        response_id=segment.borrowed.response_id,
        kept=(state.state == "shown"),
    )
    return effective, seg_rows


async def _load_projected_fallback_texts(
    segment: _ThreadSegment, *, viewer: str | None = None
) -> list[str]:
    """Best-effort replay projection fallback when a settled turn has no stored ``turn_slices``."""
    try:
        from src.server.database.conversation.replay_rows import get_replay_thread_data
        from src.server.services.history.replay.pages import read_replay_page

        effective = segment
        if segment.borrowed is not None:
            resolved_seg, rows = await _resolve_borrowed_segment(
                segment, viewer=viewer, with_rows=True
            )
            if resolved_seg is None or rows is None:
                return []
            # Keep the tighter bound if segment was already narrowed before fallback.
            if (
                segment.max_turn is not None
                and resolved_seg.max_turn is not None
                and segment.max_turn < resolved_seg.max_turn
            ):
                effective = _ThreadSegment(
                    thread_id=resolved_seg.thread_id,
                    min_turn=resolved_seg.min_turn,
                    max_turn=segment.max_turn,
                    borrowed=resolved_seg.borrowed,
                    run_horizon=resolved_seg.run_horizon,
                    response_id=resolved_seg.response_id,
                    kept=resolved_seg.kept,
                )
            else:
                effective = resolved_seg
        else:
            rows = await get_replay_thread_data(segment.thread_id)
            if rows is None:
                return []
        events: list[tuple[str, Mapping[str, Any]]] = []
        before_turn: Any = (
            effective.max_turn + 1 if effective.max_turn is not None else None
        )
        for _ in range(10):
            page, _ = await read_replay_page(
                rows,
                before_turn=before_turn,
                from_turn=effective.min_turn,
                persist=False,
            )
            for ln in page.lines:
                if ln.event not in ("user_message", "steering_delivered", "message_chunk"):
                    continue
                try:
                    data = json.loads(ln.data_json)
                except Exception:
                    continue
                if isinstance(data, Mapping) and effective.includes_turn(data.get("turn_index")):
                    events.append((ln.event, data))
            if not page.has_more or page.first_turn_index is None:
                break
            if effective.min_turn is not None and page.first_turn_index <= effective.min_turn:
                break
            before_turn = page.first_turn_index
        return extract_message_texts_from_events(events)
    except Exception:
        logger.debug(
            "Fallback replay projection unavailable for referenced-file scan on thread %s",
            segment.thread_id,
            exc_info=True,
        )
        return []


def _turn_range_sql(col: str, segment: _ThreadSegment) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if segment.min_turn is not None:
        clauses.append(f"AND {col} >= %s")
        params.append(segment.min_turn)
    if segment.max_turn is not None:
        clauses.append(f"AND {col} <= %s")
        params.append(segment.max_turn)
    return ("\n                              ".join(clauses), params)


def _response_range_sql(alias: str, segment: _ThreadSegment) -> tuple[str, list[Any]]:
    turn_sql, params = _turn_range_sql(f"{alias}.turn_index", segment)
    clauses = [turn_sql] if turn_sql else []
    if segment.run_horizon is not None:
        clauses.append(f"AND {alias}.run_seq <= %s")
        params.append(segment.run_horizon)
    return ("\n                              ".join(clauses), params)


async def load_thread_message_texts(thread: Mapping[str, Any]) -> list[str] | None:
    """Load message texts for ``thread`` from DB (returns ``None`` on DB failure so callers fail closed)."""
    segments, needs_fork_lookup, fork_viewer = _fork_segments(thread)
    if not segments:
        return []

    from src.server.database.pool import get_db_connection

    texts: list[str] = []
    unprojected_segments: list[_ThreadSegment] = []

    try:
        async with get_db_connection() as conn:
            if needs_fork_lookup:
                async with conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        """
                        SELECT metadata->'fork' AS fork
                        FROM conversation_threads
                        WHERE conversation_thread_id = %s::uuid
                        """,
                        (segments[0].thread_id,),
                    )
                    fork_row = await cur.fetchone()
                if fork_row and fork_row.get("fork"):
                    ancestors, fork_by = _parse_fork_ancestors(fork_row.get("fork"))
                    segments.extend(ancestors)
                    if fork_by:
                        fork_viewer = fork_by
            for raw_segment in segments:
                if raw_segment.borrowed is not None:
                    segment, _ = await _resolve_borrowed_segment(
                        raw_segment, viewer=fork_viewer, with_rows=False, conn=conn
                    )
                    if segment is None:
                        continue
                else:
                    segment = raw_segment

                async with conn.cursor(row_factory=dict_row) as cur:
                    q_range_sql, q_range_params = _turn_range_sql("turn_index", segment)
                    await cur.execute(
                        f"""
                        SELECT turn_index, type, content
                        FROM conversation_queries
                        WHERE conversation_thread_id = %s::uuid
                          {q_range_sql}
                        ORDER BY turn_index ASC
                        """,
                        (segment.thread_id, *q_range_params),
                    )
                    for q in await cur.fetchall():
                        if not segment.includes_turn(q.get("turn_index")):
                            continue
                        qtype = str(q.get("type") or "").lower()
                        if qtype in _SKIP_QUERY_TYPES:
                            continue
                        content = q.get("content")
                        if isinstance(content, str) and content:
                            texts.append(content)

                    r_range_sql, r_range_params = _response_range_sql("r", segment)
                    await cur.execute(
                        f"""
                        SELECT DISTINCT ON (r.turn_index)
                               r.conversation_response_id,
                               r.turn_index,
                               r.run_seq,
                               r.status,
                               ts.lines
                        FROM conversation_responses r
                        LEFT JOIN turn_slices ts
                          ON ts.conversation_response_id = r.conversation_response_id
                        WHERE r.conversation_thread_id = %s::uuid
                          AND r.status <> 'in_progress'
                          {r_range_sql}
                        ORDER BY r.turn_index ASC, r.attempt_no DESC
                        """,
                        (segment.thread_id, *r_range_params),
                    )
                    missing_slice = False
                    for r in await cur.fetchall():
                        if not segment.includes_turn(r.get("turn_index")):
                            continue
                        if "run_seq" in r and not segment.includes_run(r.get("run_seq")):
                            continue
                        if (
                            segment.borrowed is not None
                            and segment.kept
                            and r.get("turn_index") == segment.borrowed.through_turn
                            and segment.response_id is not None
                            and r.get("conversation_response_id") is not None
                            and str(r.get("conversation_response_id")) != str(segment.response_id)
                        ):
                            continue
                        lines_blob = r.get("lines")
                        if isinstance(lines_blob, str) and lines_blob:
                            texts.extend(
                                extract_message_texts_from_events(
                                    _events_from_lines_blob(lines_blob)
                                )
                            )
                        else:
                            missing_slice = True
                if missing_slice:
                    unprojected_segments.append(segment)
    except Exception:
        logger.debug(
            "Failed loading thread messages for referenced-file allowlist",
            exc_info=True,
        )
        return None

    for segment in unprojected_segments:
        texts.extend(await _load_projected_fallback_texts(segment, viewer=fork_viewer))

    return texts


async def resolve_thread_allowed_paths(
    thread: Mapping[str, Any],
    workspace: Mapping[str, Any],
    work_dir: str,
) -> frozenset[str] | None:
    """Compute the allowed file-path set for a shared thread, or ``None`` when unrestricted.

    For organization-audience ("Internal only") shared threads, restricts file access
    strictly to workspace files explicitly linked in the thread's messages.
    Fails closed (empty ``frozenset``) if message lookup fails.
    """
    raw_perms = thread.get("share_permissions") or {}
    if isinstance(raw_perms, str):
        try:
            raw_perms = json.loads(raw_perms)
        except Exception:
            raw_perms = {}
    perms = raw_perms if isinstance(raw_perms, Mapping) else {}

    if thread_audience(perms) != ORGANIZATION:
        return None

    texts = await load_thread_message_texts(thread)
    if texts is None:
        return frozenset()

    workspace_id = str(thread.get("workspace_id") or workspace.get("workspace_id") or "").strip()
    prev_dirs = previous_dir_names_of(workspace)
    prev_roots = previous_roots_of(workspace)

    allowed: set[str] = set()
    for text in texts:
        allowed.update(
            extract_referenced_files_from_text(
                text,
                workspace_id=workspace_id,
                work_dir=work_dir,
                previous_dir_names=prev_dirs,
                previous_roots=prev_roots,
            )
        )
    return frozenset(allowed)
