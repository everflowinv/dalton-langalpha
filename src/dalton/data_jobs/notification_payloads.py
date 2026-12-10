"""Deterministic data-task report delivery plans, T27 snapshot capture, and safe artifact reads.

Constructs validated, secret-redacted delivery plans from persisted run artifacts under
``.dalton-runs/<run_id>/`` without loading OpenClaw configuration or invoking external tools.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import copy
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
from typing import Any
from uuid import UUID

from src.dalton.data_jobs.manifest import discord_mirror_snapshot, find_manifest_entry
from src.dalton.data_jobs.runner_wrapper import DEFAULT_WORKSPACE_DIR, SecretRedactor
from src.dalton.data_jobs.safe_fs import (
    SafeFsError,
    safe_atomic_write_bytes,
    safe_read_contained_regular_bytes,
)

MAX_NOTIFICATION_ARTIFACT_BYTES = 20 * 1024 * 1024  # 20 MiB hard ceiling

# Keep synchronized with FEISHU_CARD_MAX_BYTES / FEISHU_CARD_MAX_ELEMENTS /
# FEISHU_CARD_TABLE_LIMIT in integrations/dalton-channel-gateway/src/channels/feishu/format.ts
FEISHU_CARD_MAX_BYTES = 30_720
FEISHU_CARD_MAX_ELEMENTS = 200
FEISHU_CARD_TABLE_LIMIT = 5
# Conservative upper bound for Feishu's uploaded image_key (img_v3_... ~44-52 chars)
_GATEWAY_IMG_KEY_PROBE = "img_v3_" + ("x" * 57)

T27_JOB_KEY = "asia-leverage-crossview-daily"
T26_JOB_KEY = "us-topbottom-dm-v23"

T27_EXPECTED_CHARTS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("cn", "cn_latest.png", ("中国", "a股")),
    ("kr", "kr_latest.png", ("韩国", "kospi")),
    ("jp", "jp_latest.png", ("日本", "日经")),
    ("tw", "tw_latest.png", ("台湾", "加权")),
)

CONTAINER_WORKSPACE_PREFIX = DEFAULT_WORKSPACE_DIR

ARTIFACT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
SAFE_FILENAME_CHARS_RE = re.compile(r"[^A-Za-z0-9._-]+")
MARKDOWN_LOCAL_IMAGE_RE = re.compile(
    r"!\[[^\]]*\]\(\s*(?!https?://)([^)\s]+)\s*\)",
    re.IGNORECASE,
)

ALLOWED_IMAGE_EXTENSIONS: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
MARKDOWN_ARTIFACT_MIME = "text/markdown"
PLAIN_TEXT_ARTIFACT_MIME = "text/plain"

CARD_MARKDOWN_MAX_CHARS = 2000
IMG_LINE_RE = re.compile(r"^IMG:(\S+)\s*$")

NOTATION_SECTION_RE = re.compile(
    r"^(?:📝\s*)?(?:来源|信源|数据源|口径说明|口径限制|信源与数据口径|说明|备注|免责声明)$"
)
COLLAPSIBLE_SUFFIX_RE = re.compile(r"[\(（](?:折叠|点击展开)[\)）]$")


class DataTaskNotificationError(ValueError):
    """Base error for deterministic data-task report preparation or artifact validation."""

    def __init__(self, message: str, *, code: str = "invalid_notification_payload") -> None:
        super().__init__(message)
        self.code = code


class DataTaskNotificationPrepError(DataTaskNotificationError):
    """Raised when task output cannot be finalized into a valid report snapshot."""

    def __init__(self, message: str, *, code: str = "report_preparation_failed") -> None:
        super().__init__(message, code=code)


class DataTaskArtifactError(DataTaskNotificationError):
    """Raised when a report artifact fails containment, symlink, type, size, or digest checks."""

    def __init__(self, message: str, *, code: str = "artifact_invalid") -> None:
        super().__init__(message, code=code)


class DataTaskArtifactNotFoundError(DataTaskArtifactError):
    """Raised when an artifact identifier is absent from the run's delivery plan."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="artifact_not_found")


@dataclass(frozen=True)
class PlanArtifactDescriptor:
    """Wire-safe immutable artifact metadata included in an authorized delivery plan."""

    artifact_id: str
    filename: str
    mime_type: str
    size_bytes: int
    sha256: str
    placeholder: str | None = None

    def to_wire_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "artifact_id": self.artifact_id,
            "filename": self.filename,
            "mime_type": self.mime_type,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
        }
        if self.placeholder is not None:
            out["placeholder"] = self.placeholder
        return out


@dataclass(frozen=True)
class InternalArtifactRef:
    """Backend-internal reference binding an opaque ``artifact_id`` to a run-relative file."""

    artifact_id: str
    rel_path: str
    filename: str
    mime_type: str
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class ValidatedArtifactBytes:
    """Bounded, digest-verified bytes served by the internal artifact endpoint."""

    artifact_id: str
    content: bytes
    mime_type: str
    filename: str
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class DataTaskDeliveryItem:
    """Single ordered message/card item in a data-task delivery plan."""

    item_index: int
    kind: str  # "feishu_card" | "text_and_file" | "text"
    text: str = ""
    card: dict[str, Any] | None = None
    images: tuple[PlanArtifactDescriptor, ...] = ()
    artifact: PlanArtifactDescriptor | None = None
    # Automation report text asks Feishu to skip the table/code card upgrade.
    plain: bool = False

    def to_wire_dict(self, *, delivery_key: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "item_index": self.item_index,
            "delivery_key": delivery_key,
            "kind": self.kind,
        }
        if self.kind == "feishu_card":
            payload["card"] = copy.deepcopy(self.card or {})
            payload["images"] = [img.to_wire_dict() for img in self.images]
            if self.text:
                payload["text"] = self.text
        elif self.kind == "text_and_file":
            payload["text"] = self.text
            if self.artifact is None:
                raise DataTaskArtifactError("text_and_file item requires an artifact")
            payload["artifact"] = self.artifact.to_wire_dict()
        else:
            payload["text"] = self.text
            if self.plain:
                payload["plain"] = True
        return payload


@dataclass(frozen=True)
class ResolvedDataTaskPlan:
    """Validated delivery plan and internal artifact table for one completed run."""

    run_id: str
    job_key: str
    items: tuple[DataTaskDeliveryItem, ...]
    artifacts_by_id: dict[str, InternalArtifactRef] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Pure Card Schema 2.0 rendering (extracted from feishu_send_card.py, no I/O)
# ---------------------------------------------------------------------------


def auto_infer_tag(title: str) -> tuple[str, str] | None:
    """Infer ``(tag_text, tag_color)`` from keywords in ``title`` matching ``feishu_send_card.py``."""
    t = title.lower()
    if "晨报" in title:
        return ("市场晨报", "blue")
    if "晚报" in title:
        return ("市场晚报", "purple")
    if "etf" in t:
        return ("ETF Tracking", "indigo")
    if "token" in t or "用量" in title:
        return ("用量与成本", "blue")
    if "ai" in t and ("投资" in title or "信号" in title or "日报" in title):
        return ("AI 投研", "purple")
    if "周报" in title or "weekly" in t or "tracker" in t:
        return ("周度 Tracking", "indigo")
    if "日报" in title or "daily" in t:
        return ("每日追踪", "blue")
    if "风险" in title or "risk" in t or "预警" in title or "alert" in t:
        return ("风险信号", "orange")
    if "监控" in title or "monitor" in t:
        return ("实时监控", "wathet")
    if "扫描" in title or "scan" in t:
        return ("趋势扫描", "turquoise")
    if "总结" in title or "summary" in t:
        return ("每日总结", "blue")
    return None


def extract_markdown_h1_title(markdown: str, default_title: str) -> str:
    """Extract the first top-level ``# ...`` heading from ``markdown`` or return ``default_title``."""
    for raw_line in markdown.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("# ") and not stripped.startswith("## "):
            extracted = stripped[2:].strip()
            if extracted:
                return extracted
    return default_title


_TABLE_DELIM_CELL_RE = re.compile(r":?-{1,}:?")
_FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_BLOCKQUOTE_STEP_RE = re.compile(r"^\s{0,3}> ?")
_LIST_MARKER_PREFIX_RE = re.compile(r"^(\s{0,3}(?:[-*+]|\d{1,9}[.)])\s+)")
_ATX_HEADING_PREFIX_RE = re.compile(r"^#{1,6}(?:\s|$)")
_TABLE_ROW_TRUNCATED_SUFFIX = "（本行过长已截断）"


def _strip_blockquote_prefix(line: str) -> tuple[int, str]:
    """Return ``(quote_depth, inner_line)`` after stripping leading GFM ``>`` markers."""
    rem = line
    depth = 0
    while True:
        m = _BLOCKQUOTE_STEP_RE.match(rem)
        if not m:
            break
        depth += 1
        rem = rem[m.end() :]
    return depth, rem


def _split_table_row_cells(line: str) -> list[str]:
    stripped = line.strip()
    if "|" not in stripped:
        return []
    parts = re.split(r"(?<!\\)\|", stripped)
    if stripped.startswith("|") and parts:
        parts = parts[1:]
    if stripped.endswith("|") and not stripped.endswith("\\|") and parts:
        parts = parts[:-1]
    return [cell.strip() for cell in parts]


def _is_table_delimiter_row(line: str, expected_cols: int) -> bool:
    if expected_cols <= 0:
        return False
    stripped = line.strip()
    if "|" not in stripped:
        # GFM allows 1-column tables with no pipe in the delimiter row when
        # alignment colons (e.g. `:---`, `---:`, `:---:`) distinguish it from `---`.
        return (
            expected_cols == 1
            and ":" in stripped
            and bool(_TABLE_DELIM_CELL_RE.fullmatch(stripped))
        )
    cells = _split_table_row_cells(stripped)
    return len(cells) == expected_cols and all(
        bool(_TABLE_DELIM_CELL_RE.fullmatch(cell)) for cell in cells
    )


def _is_table_body_row_inner(inner_line: str) -> bool:
    stripped = inner_line.strip()
    if not stripped or "|" not in stripped:
        return False
    if re.match(r"^(?:```|~~~|#{1,6}(?:\s|$))", stripped):
        return False
    return True


def _extract_markdown_segments(text: str) -> list[tuple[Any, ...]]:
    """Split Markdown into ``("text", str)`` and ``("table", hdr, sep, rows)`` segments."""
    lines = text.splitlines()
    segments: list[tuple[Any, ...]] = []
    text_buf: list[str] = []
    fence_char = ""
    fence_len = 0

    def flush_text() -> None:
        if not text_buf:
            return
        joined = "\n".join(text_buf).strip()
        text_buf.clear()
        if joined:
            segments.append(("text", joined))

    i = 0
    while i < len(lines):
        line = lines[i]
        if fence_char:
            text_buf.append(line)
            close_m = re.match(rf"^\s*{re.escape(fence_char)}{{{fence_len},}}\s*$", line)
            if close_m:
                fence_char = ""
                fence_len = 0
            i += 1
            continue

        open_m = _FENCE_OPEN_RE.match(line)
        if open_m:
            marker = open_m.group(1)
            fence_char = marker[0]
            fence_len = len(marker)
            text_buf.append(line)
            i += 1
            continue

        hdr_depth, hdr_inner = _strip_blockquote_prefix(line)
        list_m = _LIST_MARKER_PREFIX_RE.match(hdr_inner)
        list_indent = len(list_m.group(1)) if list_m else 0
        hdr_content = hdr_inner[list_indent:] if list_m else hdr_inner
        hdr_leading_spaces = len(hdr_content) - len(hdr_content.lstrip(" "))
        if (
            i + 1 < len(lines)
            and "|" in hdr_content
            and hdr_leading_spaces < 4
            and not hdr_content.startswith("\t")
            and not _ATX_HEADING_PREFIX_RE.match(hdr_content.lstrip())
            and not _FENCE_OPEN_RE.match(hdr_content)
        ):
            sep_depth, sep_inner = _strip_blockquote_prefix(lines[i + 1])
            sep_ok = sep_depth == hdr_depth
            if sep_ok and list_indent > 0:
                sep_leading_spaces = len(sep_inner) - len(sep_inner.lstrip(" "))
                sep_ok = sep_leading_spaces >= list_indent
                sep_inner = sep_inner[list_indent:]
            hdr_cells = _split_table_row_cells(hdr_content) if sep_ok else []
            if hdr_cells and _is_table_delimiter_row(sep_inner, len(hdr_cells)):
                flush_text()
                j = i + 2
                while j < len(lines) and not _FENCE_OPEN_RE.match(lines[j]):
                    row_depth, row_inner = _strip_blockquote_prefix(lines[j])
                    if row_depth != hdr_depth:
                        break
                    if list_indent > 0:
                        row_leading_spaces = len(row_inner) - len(row_inner.lstrip(" "))
                        if row_leading_spaces < list_indent:
                            break
                        row_inner = row_inner[list_indent:]
                    if not _is_table_body_row_inner(row_inner):
                        break
                    j += 1
                segments.append(("table", line, lines[i + 1], lines[i + 2 : j]))
                i = j
                continue

        text_buf.append(line)
        i += 1

    flush_text()
    return segments


def count_markdown_tables(text: str) -> int:
    """Count GFM Markdown tables in ``text`` outside fenced code blocks."""
    if "|" not in text:
        return 0
    return sum(1 for seg in _extract_markdown_segments(text) if seg[0] == "table")


def _count_card_tables(node: Any) -> int:
    if isinstance(node, Mapping):
        total = 0
        content = node.get("content")
        if isinstance(content, str):
            total += count_markdown_tables(content)
        for key, val in node.items():
            if key != "content" and isinstance(val, (Mapping, list)):
                total += _count_card_tables(val)
        return total
    if isinstance(node, list):
        return sum(_count_card_tables(item) for item in node)
    return 0


def feishu_card_within_table_limit(
    card: Mapping[str, Any],
    *,
    max_tables: int = FEISHU_CARD_TABLE_LIMIT,
) -> bool:
    """Return True when ``card`` contains at most ``max_tables`` Markdown tables."""
    return _count_card_tables(card) <= max(1, int(max_tables))


def _split_plain_text_blocks(text: str, max_chars: int) -> list[str]:
    remaining = text.strip()
    blocks: list[str] = []

    while remaining:
        if len(remaining) <= max_chars:
            blocks.append(remaining)
            break

        split_at = remaining.rfind("\n\n", 0, max_chars + 1)
        if split_at < max_chars // 2:
            split_at = remaining.rfind("\n", 0, max_chars + 1)
        if split_at < max_chars // 2:
            split_at = max_chars

        block = remaining[:split_at].rstrip()
        if block:
            blocks.append(block)
        remaining = remaining[split_at:].lstrip("\n")

    return blocks


def _split_table_rows_with_header(
    header_line: str,
    sep_line: str,
    rows: list[str],
    *,
    fits_text: Callable[[str], bool],
) -> list[str]:
    prefix = f"{header_line}\n{sep_line}"
    if not rows:
        return [prefix]
    chunks: list[str] = []
    buf: list[str] = []
    for row in rows:
        candidate = prefix + "\n" + "\n".join([*buf, row])
        if buf and not fits_text(candidate):
            chunks.append(prefix + "\n" + "\n".join(buf))
            buf = [row]
        else:
            buf.append(row)
    if buf:
        chunks.append(prefix + "\n" + "\n".join(buf))
    return chunks


def _truncate_table_row_to_fit(
    header_line: str,
    sep_line: str,
    row_line: str,
    *,
    fits_text: Callable[[str], bool],
) -> str:
    """Truncate one oversized table row so ``header + sep + row`` fits with headers intact."""
    prefix = f"{header_line}\n{sep_line}\n"
    if fits_text(prefix + row_line):
        return prefix + row_line
    stripped = row_line.rstrip()
    closing_pipe = " |" if stripped.endswith("|") and not stripped.endswith("\\|") else ""
    marker = f"{_TABLE_ROW_TRUNCATED_SUFFIX}{closing_pipe}"
    lo, hi = 0, len(stripped)
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate_row = stripped[:mid].rstrip() + marker
        if fits_text(prefix + candidate_row):
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    truncated = stripped[:best].rstrip() + marker
    if fits_text(prefix + truncated):
        return prefix + truncated
    return prefix + marker


def _split_table_to_fitting_chunks(
    header_line: str,
    sep_line: str,
    rows: list[str],
    *,
    fits_text: Callable[[str], bool],
) -> list[str]:
    """Split a table across chunks, repeating headers and truncating single oversized rows."""
    out: list[str] = []
    for sub_tbl in _split_table_rows_with_header(
        header_line,
        sep_line,
        rows,
        fits_text=fits_text,
    ):
        if fits_text(sub_tbl):
            out.append(sub_tbl)
            continue
        sub_lines = sub_tbl.splitlines()
        sub_rows = sub_lines[2:] if len(sub_lines) > 2 else []
        if not sub_rows:
            out.append(sub_tbl)
            continue
        for single_row in sub_rows:
            out.append(
                _truncate_table_row_to_fit(
                    header_line,
                    sep_line,
                    single_row,
                    fits_text=fits_text,
                )
            )
    return out


def split_markdown_blocks(text: str, max_chars: int = CARD_MARKDOWN_MAX_CHARS) -> list[str]:
    """Split Markdown without dropping content, repeating headers when tables split."""
    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [cleaned]

    units: list[str] = []
    for seg in _extract_markdown_segments(cleaned):
        if seg[0] == "table":
            _, hdr, sep, rows = seg
            full_table = hdr + "\n" + sep + ("\n" + "\n".join(rows) if rows else "")
            if len(full_table) <= max_chars:
                units.append(full_table)
            else:
                # Keep an oversized single row (> max_chars) paired with its table header
                # instead of breaking it into headerless plain-text fragments; card-level
                # chunking enforces the gateway byte ceiling with truncation if needed.
                units.extend(
                    _split_table_rows_with_header(
                        hdr,
                        sep,
                        rows,
                        fits_text=lambda cand: len(cand) <= max_chars,
                    )
                )
        else:
            units.extend(_split_plain_text_blocks(seg[1], max_chars))

    blocks: list[str] = []
    current = ""
    for unit in units:
        if not current:
            current = unit
        elif len(current) + 2 + len(unit) <= max_chars:
            current = f"{current}\n\n{unit}"
        else:
            blocks.append(current)
            current = unit
    if current:
        blocks.append(current)
    return blocks


def content_to_elements(text: str) -> list[dict[str, Any]]:
    """Convert Markdown text with ``IMG:<placeholder>`` lines into Card 2.0 elements."""
    elements: list[dict[str, Any]] = []
    buf: list[str] = []

    def flush_text() -> None:
        chunk = "\n".join(buf).strip()
        buf.clear()
        if chunk:
            for block in split_markdown_blocks(chunk):
                elements.append({"tag": "markdown", "content": block})

    for line in text.split("\n"):
        m = IMG_LINE_RE.match(line.strip())
        if m:
            flush_text()
            elements.append({"tag": "__img__", "path": m.group(1)})
        else:
            buf.append(line)
    flush_text()
    return elements


def _replace_card_img_placeholders_for_size(node: Any) -> Any:
    """Clone ``node`` replacing ``__img__`` placeholders with gateway ``img`` shape."""
    if isinstance(node, list):
        return [_replace_card_img_placeholders_for_size(item) for item in node]
    if isinstance(node, Mapping):
        if node.get("tag") == "__img__":
            raw_alt = node.get("alt")
            if isinstance(raw_alt, Mapping):
                alt_obj: dict[str, Any] = copy.deepcopy(dict(raw_alt))
            else:
                alt_obj = {
                    "tag": "plain_text",
                    "content": raw_alt if isinstance(raw_alt, str) else "",
                }
            return {
                "tag": "img",
                "img_key": _GATEWAY_IMG_KEY_PROBE,
                "alt": alt_obj,
                "mode": "fit_horizontal",
                "preview": True,
            }
        return {
            key: _replace_card_img_placeholders_for_size(val)
            for key, val in node.items()
        }
    return node


def feishu_card_serialized_utf8_bytes(card: Mapping[str, Any]) -> int:
    """Measure the exact UTF-8 byte size of ``card`` as compact JSON sent to Feishu gateway."""
    return len(json.dumps(card, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def feishu_card_gateway_utf8_bytes(card: Mapping[str, Any]) -> int:
    """Measure ``card`` UTF-8 bytes after conservative gateway ``__img__`` expansion."""
    expanded = _replace_card_img_placeholders_for_size(card)
    return feishu_card_serialized_utf8_bytes(expanded)


def is_feishu_card_within_envelope(
    card: Mapping[str, Any],
    *,
    max_bytes: int = FEISHU_CARD_MAX_BYTES,
    max_elements: int = FEISHU_CARD_MAX_ELEMENTS,
    max_tables: int = FEISHU_CARD_TABLE_LIMIT,
) -> bool:
    """Return True when ``card`` fits within gateway byte, element, and table ceilings."""
    if feishu_card_gateway_utf8_bytes(card) > max_bytes:
        return False
    body = card.get("body")
    elements = body.get("elements") if isinstance(body, Mapping) else card.get("elements")
    if isinstance(elements, list):
        total_elements = len(elements)
        for element in elements:
            if (
                isinstance(element, Mapping)
                and element.get("tag") == "action"
                and isinstance(element.get("actions"), list)
            ):
                total_elements += len(element["actions"])
        if total_elements > max_elements:
            return False
    if not feishu_card_within_table_limit(card, max_tables=max_tables):
        return False
    return True


def _parse_markdown_sections_and_subtitle(
    markdown: str,
    title: str,
    subtitle: str = "",
) -> tuple[list[dict[str, Any]], str]:
    sections: list[dict[str, Any]] = []
    current_section: dict[str, Any] = {"title": "", "content": []}

    def flush_current_section() -> None:
        nonlocal current_section
        content = current_section["content"]
        while content and not content[0].strip():
            content.pop(0)
        while content and not content[-1].strip():
            content.pop()
        section_title = str(current_section["title"] or "").strip()
        is_duplicate_card_title = bool(
            section_title and not content and title.strip().startswith(section_title)
        )
        if content or (section_title and not is_duplicate_card_title):
            sections.append(current_section)
        current_section = {"title": "", "content": []}

    lines = markdown.strip().split("\n")
    i = 0
    extracted_subtitle = ""

    while i < len(lines):
        line = lines[i]
        if line.startswith("# ") and not line.startswith("## "):
            if not subtitle and i + 1 < len(lines) and lines[i + 1].startswith("> "):
                extracted_subtitle = lines[i + 1][2:].strip()
                i += 2
                continue
            i += 1
            continue

        heading = re.match(r"^#{2,4}\s+(.+?)\s*$", line)
        if heading:
            flush_current_section()
            current_section = {"title": heading.group(1), "content": []}
            i += 1
            continue

        current_section["content"].append(line)
        i += 1

    flush_current_section()
    return sections, (subtitle or extracted_subtitle)


def _build_feishu_card_header(
    title: str,
    subtitle: str = "",
    header_template: str = "indigo",
    tag: str = "",
    tag_color: str = "",
) -> dict[str, Any]:
    header: dict[str, Any] = {
        "title": {"tag": "plain_text", "content": title},
        "template": header_template or "indigo",
    }
    if subtitle:
        header["subtitle"] = {"tag": "plain_text", "content": subtitle}

    if tag:
        header["text_tag_list"] = [
            {
                "tag": "text_tag",
                "text": {"tag": "plain_text", "content": tag},
                "color": tag_color or "blue",
            }
        ]
    else:
        inferred = auto_infer_tag(title)
        if inferred:
            header["text_tag_list"] = [
                {
                    "tag": "text_tag",
                    "text": {"tag": "plain_text", "content": inferred[0]},
                    "color": tag_color or inferred[1],
                }
            ]
    return header


def _sections_to_card_elements(
    sections: list[dict[str, Any]],
    *,
    raw_markdown: str = "",
) -> list[dict[str, Any]]:
    elements: list[dict[str, Any]] = []
    titled_sections = [s for s in sections if s["title"]]

    if not titled_sections:
        fallback_text = (
            raw_markdown.strip()
            if raw_markdown.strip()
            else "\n".join(
                "\n".join(s.get("content") or []).strip() for s in sections
            ).strip()
        )
        elements.extend(content_to_elements(fallback_text))
        return elements

    for section in sections:
        sec_title = str(section["title"]).strip()
        if not sec_title:
            continue

        section_text = "\n".join(section["content"]).strip()

        if NOTATION_SECTION_RE.match(_SECTION_CONT_SUFFIX_RE.sub("", sec_title).strip()):
            if elements and elements[-1].get("tag") != "hr":
                elements.append({"tag": "hr"})
            notation_lines = [
                f"<font color='grey'>{ln}</font>" if ln.strip() else ""
                for ln in f"**{sec_title}**\n{section_text}".splitlines()
            ]
            elements.append(
                {
                    "tag": "markdown",
                    "text_size": "notation",
                    "content": "\n".join(notation_lines),
                }
            )
            continue

        is_collapsible = bool(COLLAPSIBLE_SUFFIX_RE.search(sec_title)) or sec_title.startswith(
            ("例行披露", "长尾")
        )
        if is_collapsible:
            if elements and elements[-1].get("tag") != "hr":
                elements.append({"tag": "hr"})
            clean_title = COLLAPSIBLE_SUFFIX_RE.sub("", sec_title).strip()
            inner_elements = content_to_elements(section_text)
            elements.append(
                {
                    "tag": "collapsible_panel",
                    "expanded": False,
                    "header": {
                        "title": {
                            "tag": "markdown",
                            "content": f"**{clean_title}**",
                        },
                        "vertical_align": "center",
                        "padding": "4px 8px 4px 8px",
                        "icon": {
                            "tag": "standard_icon",
                            "token": "down-small-ccm_outlined",
                            "size": "12px 12px",
                        },
                        "icon_position": "right",
                        "icon_expanded_angle": -180,
                    },
                    "border": {"color": "grey", "corner_radius": "6px"},
                    "vertical_spacing": "6px",
                    "padding": "8px 8px 8px 8px",
                    "elements": inner_elements,
                }
            )
            continue

        section_content = f"**{sec_title}**\n\n{section_text}"
        elements.extend(content_to_elements(section_content))
        elements.append({"tag": "hr"})

    while elements and elements[-1].get("tag") == "hr":
        elements.pop()
    return elements


def _build_feishu_card(
    header: dict[str, Any],
    elements: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "schema": "2.0",
        "config": {
            "wide_screen_mode": True,
            "update_multi": True,
        },
        "header": header,
        "body": {
            "direction": "vertical",
            "vertical_spacing": "8px",
            "elements": elements,
        },
    }


def _split_oversized_section(
    sec_title: str,
    section_text: str,
    *,
    fits_fn: Callable[[list[dict[str, Any]]], bool],
) -> list[dict[str, Any]]:
    """Split a single oversized section along table/paragraph/line/char boundaries."""
    segments = _extract_markdown_segments(section_text.strip())
    if not segments:
        return [{"title": sec_title, "content": []}]

    def make_sec(part_index: int, lines: list[str]) -> dict[str, Any]:
        eff_title = (
            sec_title
            if not sec_title or part_index == 0
            else f"{sec_title}（续）"
        )
        return {"title": eff_title, "content": lines}

    def fits_single(part_index: int, text: str) -> bool:
        sec = make_sec(part_index, text.splitlines() if text else [])
        return fits_fn([sec])

    def split_plain_unit(unit_text: str) -> list[str]:
        parts = [p for p in re.split(r"\n{2,}", unit_text.strip()) if p.strip()]
        if len(parts) <= 1:
            parts = [ln for ln in unit_text.splitlines() if ln]
        out: list[str] = []
        for unit in parts:
            if fits_single(0, unit) and fits_single(1, unit):
                out.append(unit)
                continue
            lines = unit.splitlines() if "\n" in unit else [unit]
            for ln in lines:
                if fits_single(0, ln) and fits_single(1, ln):
                    out.append(ln)
                    continue
                rem = ln
                while rem:
                    lo, hi = 1, len(rem)
                    best = 1
                    while lo <= hi:
                        mid = (lo + hi) // 2
                        cand = rem[:mid]
                        if fits_single(0, cand) and fits_single(1, cand):
                            best = mid
                            lo = mid + 1
                        else:
                            hi = mid - 1
                    out.append(rem[:best])
                    rem = rem[best:]
        return out

    # Break any oversized table (repeating its header) or plain-text paragraph/line.
    normalized_units: list[str] = []
    for seg in segments:
        if seg[0] == "table":
            _, hdr, sep, rows = seg
            full_table = hdr + "\n" + sep + ("\n" + "\n".join(rows) if rows else "")
            if fits_single(0, full_table) and fits_single(1, full_table):
                normalized_units.append(full_table)
            else:
                normalized_units.extend(
                    _split_table_to_fitting_chunks(
                        hdr,
                        sep,
                        rows,
                        fits_text=lambda cand: fits_single(0, cand) and fits_single(1, cand),
                    )
                )
        else:
            normalized_units.extend(split_plain_unit(seg[1]))

    out_sections: list[dict[str, Any]] = []
    buf: list[str] = []
    sep = "\n\n"
    for unit in normalized_units:
        candidate_text = sep.join([*buf, unit]) if buf else unit
        if buf and not fits_single(len(out_sections), candidate_text):
            out_sections.append(
                make_sec(len(out_sections), sep.join(buf).splitlines())
            )
            buf = [unit]
        else:
            buf.append(unit)
    if buf:
        out_sections.append(
            make_sec(len(out_sections), sep.join(buf).splitlines())
        )
    return out_sections


def markdown_to_card_elements(
    markdown: str,
    title: str,
    subtitle: str = "",
    header_template: str = "indigo",
    tag: str = "",
    tag_color: str = "",
) -> dict[str, Any]:
    """Deterministically render Markdown into a Feishu Card Schema 2.0 JSON object."""
    sections, effective_subtitle = _parse_markdown_sections_and_subtitle(
        markdown, title, subtitle
    )
    header = _build_feishu_card_header(
        title=title,
        subtitle=effective_subtitle,
        header_template=header_template,
        tag=tag,
        tag_color=tag_color,
    )
    elements = _sections_to_card_elements(sections, raw_markdown=markdown)
    return _build_feishu_card(header, elements)


def markdown_to_card_chunks(
    markdown: str,
    title: str,
    subtitle: str = "",
    header_template: str = "indigo",
    tag: str = "",
    tag_color: str = "",
    *,
    max_bytes: int = FEISHU_CARD_MAX_BYTES,
    max_elements: int = FEISHU_CARD_MAX_ELEMENTS,
    max_tables: int = FEISHU_CARD_TABLE_LIMIT,
) -> list[dict[str, Any]]:
    """Render Markdown into one or more Feishu Schema 2.0 cards within gateway limits.

    When the single card fits within ``max_bytes`` (conservative gateway UTF-8),
    ``max_elements``, and ``max_tables``, returns ``[card]`` unchanged. Otherwise
    splits the body by sections/tables into multiple cards and numbers each card
    header ``（i/N）``.
    """
    sections, effective_subtitle = _parse_markdown_sections_and_subtitle(
        markdown, title, subtitle
    )
    single_header = _build_feishu_card_header(
        title=title,
        subtitle=effective_subtitle,
        header_template=header_template,
        tag=tag,
        tag_color=tag_color,
    )
    single_elements = _sections_to_card_elements(sections, raw_markdown=markdown)
    single_card = _build_feishu_card(single_header, single_elements)
    if is_feishu_card_within_envelope(
        single_card,
        max_bytes=max_bytes,
        max_elements=max_elements,
        max_tables=max_tables,
    ):
        return [single_card]

    probe_header = _build_feishu_card_header(
        title=f"{title}（999/999）",
        subtitle=effective_subtitle,
        header_template=header_template,
        tag=tag,
        tag_color=tag_color,
    )

    def _bucket_fits(bucket_sections: list[dict[str, Any]], *, fallback_md: str = "") -> bool:
        elems = _sections_to_card_elements(bucket_sections, raw_markdown=fallback_md)
        probe_card = _build_feishu_card(probe_header, elems)
        return is_feishu_card_within_envelope(
            probe_card,
            max_bytes=max_bytes,
            max_elements=max_elements,
            max_tables=max_tables,
        )

    titled_sections = [s for s in sections if s["title"]]
    atomic_sections: list[dict[str, Any]] = []
    if not titled_sections:
        for sub in _split_oversized_section(
            "",
            markdown.strip(),
            fits_fn=lambda cand: _bucket_fits(
                cand,
                fallback_md="\n".join(cand[0].get("content") or []),
            ),
        ):
            atomic_sections.append(sub)
    else:
        for sec in titled_sections:
            if _bucket_fits([sec]):
                atomic_sections.append(sec)
            else:
                sec_title = str(sec["title"]).strip()
                sec_text = "\n".join(sec.get("content") or []).strip()
                atomic_sections.extend(
                    _split_oversized_section(
                        sec_title,
                        sec_text,
                        fits_fn=lambda cand: _bucket_fits(cand),
                    )
                )

    buckets: list[list[dict[str, Any]]] = []
    if not titled_sections:
        for sec in atomic_sections:
            buckets.append([sec])
    else:
        current_bucket: list[dict[str, Any]] = []
        for sec in atomic_sections:
            candidate = [*current_bucket, sec]
            if current_bucket and not _bucket_fits(candidate):
                buckets.append(current_bucket)
                current_bucket = [sec]
            else:
                current_bucket = candidate
        if current_bucket:
            buckets.append(current_bucket)

    total = len(buckets)
    cards: list[dict[str, Any]] = []
    for idx, bucket in enumerate(buckets, start=1):
        chunk_title = f"{title}（{idx}/{total}）" if total > 1 else title
        header = _build_feishu_card_header(
            title=chunk_title,
            subtitle=effective_subtitle,
            header_template=header_template,
            tag=tag,
            tag_color=tag_color,
        )
        if not titled_sections:
            elems = _sections_to_card_elements(
                [],
                raw_markdown="\n".join(bucket[0].get("content") or []),
            )
        else:
            elems = _sections_to_card_elements(bucket)
        cards.append(_build_feishu_card(header, elems))
    for idx, chunk_card in enumerate(cards, start=1):
        if not is_feishu_card_within_envelope(
            chunk_card,
            max_bytes=max_bytes,
            max_elements=max_elements,
            max_tables=max_tables,
        ):
            raise DataTaskNotificationError(
                f"Feishu card chunk {idx}/{len(cards)} cannot be split within gateway envelope "
                f"({feishu_card_gateway_utf8_bytes(chunk_card)} bytes, max {max_bytes})",
                code="card_limit_exceeded",
            )
    return cards


def split_feishu_card_to_chunks(
    card: Mapping[str, Any],
    *,
    max_bytes: int = FEISHU_CARD_MAX_BYTES,
    max_elements: int = FEISHU_CARD_MAX_ELEMENTS,
    max_tables: int = FEISHU_CARD_TABLE_LIMIT,
) -> list[dict[str, Any]]:
    """Split a pre-built Schema 2.0 (or 1.0) card into gateway-compliant chunks."""
    normalized = _upgrade_card_envelope_if_needed(card)
    if is_feishu_card_within_envelope(
        normalized,
        max_bytes=max_bytes,
        max_elements=max_elements,
        max_tables=max_tables,
    ):
        return [normalized]

    header_base = copy.deepcopy(dict(normalized.get("header") or {}))
    config_base = copy.deepcopy(
        dict(normalized.get("config") or {"wide_screen_mode": True, "update_multi": True})
    )
    body_raw = normalized.get("body") if isinstance(normalized.get("body"), Mapping) else {}
    body_meta = {
        k: copy.deepcopy(v)
        for k, v in body_raw.items()
        if k != "elements"
    }
    raw_elements = list(body_raw.get("elements") or [])

    def _numbered_header(title_suffix: str) -> dict[str, Any]:
        hdr = copy.deepcopy(header_base)
        title_obj = hdr.get("title")
        if isinstance(title_obj, dict) and isinstance(title_obj.get("content"), str):
            title_obj["content"] = f"{title_obj['content']}{title_suffix}"
        elif title_suffix:
            hdr["title"] = {"tag": "plain_text", "content": title_suffix.strip("（）")}
        return hdr

    probe_header = _numbered_header("（999/999）")

    def _make_card(hdr: dict[str, Any], elems: list[dict[str, Any]]) -> dict[str, Any]:
        cleaned = list(elems)
        while cleaned and isinstance(cleaned[0], Mapping) and cleaned[0].get("tag") == "hr":
            cleaned.pop(0)
        while cleaned and isinstance(cleaned[-1], Mapping) and cleaned[-1].get("tag") == "hr":
            cleaned.pop()
        if not cleaned:
            cleaned = list(elems)
        return {
            "schema": "2.0",
            "config": copy.deepcopy(config_base),
            "header": hdr,
            "body": {**copy.deepcopy(body_meta), "elements": cleaned},
        }

    def _elems_fit(elems: list[dict[str, Any]]) -> bool:
        return is_feishu_card_within_envelope(
            _make_card(probe_header, elems),
            max_bytes=max_bytes,
            max_elements=max_elements,
            max_tables=max_tables,
        )

    def _split_markdown_element(
        el: dict[str, Any],
        *,
        fits_fn: Callable[[list[dict[str, Any]]], bool] | None = None,
    ) -> list[dict[str, Any]]:
        fit_check = fits_fn or _elems_fit
        content = str(el.get("content") or "")
        template = {k: v for k, v in el.items() if k != "content"}
        if fit_check([{**template, "content": content}]):
            return [el]

        segments = _extract_markdown_segments(content)
        units: list[str] = []
        for seg in segments:
            if seg[0] == "table":
                _, hdr, sep, rows = seg
                full_tbl = hdr + "\n" + sep + ("\n" + "\n".join(rows) if rows else "")
                if fit_check([{**template, "content": full_tbl}]):
                    units.append(full_tbl)
                else:
                    units.extend(
                        _split_table_to_fitting_chunks(
                            hdr,
                            sep,
                            rows,
                            fits_text=lambda cand: fit_check([{**template, "content": cand}]),
                        )
                    )
            else:
                para_parts = [p for p in re.split(r"\n{2,}", seg[1].strip()) if p.strip()]
                for part in para_parts or [seg[1]]:
                    if fit_check([{**template, "content": part}]):
                        units.append(part)
                    else:
                        for ln in part.splitlines() or [part]:
                            if fit_check([{**template, "content": ln}]):
                                units.append(ln)
                            else:
                                rem = ln
                                while rem:
                                    lo, hi = 1, len(rem)
                                    best = 1
                                    while lo <= hi:
                                        mid = (lo + hi) // 2
                                        if fit_check([{**template, "content": rem[:mid]}]):
                                            best = mid
                                            lo = mid + 1
                                        else:
                                            hi = mid - 1
                                    units.append(rem[:best])
                                    rem = rem[best:]

        out: list[dict[str, Any]] = []
        buf: list[str] = []
        for u in units:
            cand = "\n\n".join([*buf, u]) if buf else u
            if buf and not fit_check([{**template, "content": cand}]):
                out.append({**copy.deepcopy(template), "content": "\n\n".join(buf)})
                buf = [u]
            else:
                buf.append(u)
        if buf:
            out.append({**copy.deepcopy(template), "content": "\n\n".join(buf)})
        return out

    atomic_elements: list[dict[str, Any]] = []
    for el in raw_elements:
        if not isinstance(el, dict):
            continue
        if _elems_fit([el]):
            atomic_elements.append(el)
            continue
        if el.get("tag") == "markdown" and isinstance(el.get("content"), str):
            atomic_elements.extend(_split_markdown_element(el))
            continue
        if el.get("tag") == "collapsible_panel" and isinstance(el.get("elements"), list):
            def _panel_with(items: list[dict[str, Any]], idx: int, panel_el: dict[str, Any] = el) -> dict[str, Any]:
                panel_copy = copy.deepcopy(panel_el)
                panel_copy["elements"] = items
                if idx > 0:
                    p_title = ((panel_copy.get("header") or {}).get("title") or {})
                    if isinstance(p_title, dict) and isinstance(p_title.get("content"), str):
                        p_title["content"] = f"{p_title['content']}（续）"
                return panel_copy

            def _panel_elems_fit(items: list[dict[str, Any]]) -> bool:
                return _elems_fit([_panel_with(items, 0)]) and _elems_fit([_panel_with(items, 1)])

            inner_atomic: list[dict[str, Any]] = []
            for inner_el in el["elements"]:
                if isinstance(inner_el, dict) and inner_el.get("tag") == "markdown" and isinstance(inner_el.get("content"), str):
                    inner_atomic.extend(_split_markdown_element(inner_el, fits_fn=_panel_elems_fit))
                elif isinstance(inner_el, dict):
                    inner_atomic.append(inner_el)
            panel_buf: list[dict[str, Any]] = []
            panel_idx = 0

            for item in inner_atomic:
                cand_panel = _panel_with([*panel_buf, item], panel_idx)
                if panel_buf and not _elems_fit([cand_panel]):
                    atomic_elements.append(_panel_with(panel_buf, panel_idx))
                    panel_idx += 1
                    panel_buf = [item]
                else:
                    panel_buf.append(item)
            if panel_buf:
                atomic_elements.append(_panel_with(panel_buf, panel_idx))
            continue
        atomic_elements.append(el)

    buckets: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for el in atomic_elements:
        if el.get("tag") == "hr" and not current:
            continue
        cand = [*current, el]
        if current and not _elems_fit(cand):
            buckets.append(current)
            current = [] if el.get("tag") == "hr" else [el]
        else:
            current = cand
    if current:
        buckets.append(current)

    total = len(buckets)
    result_cards = [
        _make_card(_numbered_header(f"（{idx}/{total}）" if total > 1 else ""), bucket)
        for idx, bucket in enumerate(buckets, start=1)
    ]
    for idx, chunk_card in enumerate(result_cards, start=1):
        if not is_feishu_card_within_envelope(
            chunk_card,
            max_bytes=max_bytes,
            max_elements=max_elements,
            max_tables=max_tables,
        ):
            raise DataTaskNotificationError(
                f"Feishu card chunk {idx}/{len(result_cards)} cannot be split within gateway envelope "
                f"({feishu_card_gateway_utf8_bytes(chunk_card)} bytes, max {max_bytes})",
                code="card_limit_exceeded",
            )
    return result_cards


_CARD_TITLE_SPLIT_SUFFIX_RE = re.compile(r"（\d+/\d+）$")
_PANEL_CONT_SUFFIX_RE = re.compile(r"（续）(\*\*)?$")
_BOLD_HEADING_LINE_RE = re.compile(r"^\*\*(.+?)\*\*\s*$")
_SECTION_CONT_SUFFIX_RE = re.compile(r"（续）$")
_FONT_TAG_RE = re.compile(r"</?font\b[^>]*>", re.IGNORECASE)


def extract_feishu_cards_body_fingerprint(cards: Sequence[Mapping[str, Any]]) -> str:
    """Return a canonical SHA-256 fingerprint of the logical body across cards.

    Ignores split numbering (``（i/N）``), section/panel continuation markers
    (``（续）``), boundary ``hr`` dividers, markdown element chunk boundaries,
    and repeated GFM table headers introduced when a single oversized card is
    split into multiple compliant cards.
    """
    tokens: list[str] = []
    last_table_hdr: tuple[str, str] | None = None
    last_panel_title: str | None = None
    last_section_title: str | None = None
    at_section_boundary = True
    prev_was_notation = False

    def _emit_text_token(norm_text: str) -> None:
        if not norm_text:
            return
        if tokens and tokens[-1].startswith("txt:"):
            tokens[-1] = f"{tokens[-1]} {norm_text}"
        else:
            tokens.append(f"txt:{norm_text}")

    def _strip_section_continuation_heading(
        raw_text: str,
        *,
        allow_section_title_update: bool,
    ) -> str:
        nonlocal last_section_title
        lines = raw_text.splitlines()
        if not lines:
            return raw_text
        unwrapped_first = _FONT_TAG_RE.sub("", lines[0]).strip()
        m = _BOLD_HEADING_LINE_RE.match(unwrapped_first)
        if not m:
            return raw_text
        heading = m.group(1).strip()
        if _SECTION_CONT_SUFFIX_RE.search(heading):
            base = _SECTION_CONT_SUFFIX_RE.sub("", heading).strip()
            if base and base == last_section_title:
                rest = "\n".join(lines[1:]).lstrip("\n")
                return rest
        if allow_section_title_update and heading:
            last_section_title = _SECTION_CONT_SUFFIX_RE.sub("", heading).strip()
        return raw_text

    def _emit_markdown(text: str, *, is_section_start: bool) -> bool:
        nonlocal last_table_hdr
        first_text_seg = is_section_start
        emitted_any = False
        for seg in _extract_markdown_segments(text):
            if seg[0] == "table":
                first_text_seg = False
                _, hdr, sep, rows = seg
                hdr_norm = (re.sub(r"\s+", " ", hdr).strip(), re.sub(r"\s+", " ", sep).strip())
                if hdr_norm != last_table_hdr:
                    tokens.append(f"tbl:{hdr_norm[0]}|{hdr_norm[1]}")
                    last_table_hdr = hdr_norm
                    emitted_any = True
                for row in rows:
                    row_norm = re.sub(r"\s+", " ", row).strip()
                    if row_norm:
                        tokens.append(f"row:{row_norm}")
                        emitted_any = True
            else:
                cleaned_seg = _strip_section_continuation_heading(
                    seg[1],
                    allow_section_title_update=first_text_seg,
                )
                first_text_seg = False
                norm = re.sub(r"\s+", " ", cleaned_seg).strip()
                if not norm:
                    continue
                last_table_hdr = None
                _emit_text_token(norm)
                emitted_any = True
        return emitted_any

    def _walk_elements(elements: Sequence[Any]) -> None:
        nonlocal last_panel_title, last_table_hdr, at_section_boundary, prev_was_notation
        for el in elements:
            if not isinstance(el, Mapping):
                continue
            tag = el.get("tag")
            if tag == "hr":
                at_section_boundary = True
                prev_was_notation = False
                continue
            if tag == "markdown" and isinstance(el.get("content"), str):
                is_notation = el.get("text_size") == "notation"
                boundary = at_section_boundary or (prev_was_notation and not is_notation)
                emitted = _emit_markdown(el["content"], is_section_start=boundary)
                if emitted or el["content"].strip():
                    at_section_boundary = is_notation and not prev_was_notation
                    prev_was_notation = is_notation
            elif tag == "__img__":
                last_table_hdr = None
                at_section_boundary = False
                prev_was_notation = False
                tokens.append(f"img:{str(el.get('path') or '').strip()}")
            elif tag == "img":
                last_table_hdr = None
                at_section_boundary = False
                prev_was_notation = False
                tokens.append(f"img_key:{str(el.get('img_key') or '').strip()}")
            elif tag == "collapsible_panel":
                p_header = el.get("header") if isinstance(el.get("header"), Mapping) else {}
                p_title_obj = p_header.get("title") if isinstance(p_header.get("title"), Mapping) else {}
                p_title = str(p_title_obj.get("content") or "").strip()
                if p_title:
                    p_title = _PANEL_CONT_SUFFIX_RE.sub(lambda m: m.group(1) or "", p_title).strip()
                    if p_title != last_panel_title:
                        tokens.append(f"panel:{re.sub(r'\s+', ' ', p_title)}")
                        last_panel_title = p_title
                inner = el.get("elements")
                if isinstance(inner, list):
                    _walk_elements(inner)
                at_section_boundary = True
                prev_was_notation = False
            else:
                text_val = el.get("content")
                if isinstance(text_val, str) and text_val.strip():
                    last_table_hdr = None
                    at_section_boundary = False
                    prev_was_notation = False
                    tokens.append(f"{tag}:{re.sub(r'\s+', ' ', text_val).strip()}")

    first_title: str | None = None
    first_subtitle: str | None = None
    for card in cards:
        if not isinstance(card, Mapping):
            continue
        at_section_boundary = True
        prev_was_notation = False
        hdr = card.get("header") if isinstance(card.get("header"), Mapping) else {}
        t_obj = hdr.get("title") if isinstance(hdr.get("title"), Mapping) else {}
        t_str = _CARD_TITLE_SPLIT_SUFFIX_RE.sub("", str(t_obj.get("content") or "").strip()).strip()
        if first_title is None and t_str:
            first_title = t_str
            tokens.append(f"title:{t_str}")
        sub_obj = hdr.get("subtitle") if isinstance(hdr.get("subtitle"), Mapping) else {}
        sub_str = str(sub_obj.get("content") or "").strip()
        if first_subtitle is None and sub_str:
            first_subtitle = sub_str
            tokens.append(f"subtitle:{sub_str}")
        body = card.get("body") if isinstance(card.get("body"), Mapping) else {}
        elements = body.get("elements") if isinstance(body.get("elements"), list) else card.get("elements")
        if isinstance(elements, list):
            _walk_elements(elements)

    encoded = "\n".join(tokens).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


# ---------------------------------------------------------------------------
# Symlink-proof file access & image validation
# ---------------------------------------------------------------------------


def normalize_run_uuid(run_id: str) -> str:
    """Validate and canonicalize ``run_id`` as a lowercase UUID string."""
    cleaned = str(run_id or "").strip()
    if not cleaned:
        raise DataTaskArtifactError("run_id is required", code="invalid_run_id")
    try:
        return str(UUID(cleaned))
    except ValueError as exc:
        raise DataTaskArtifactError(f"Invalid run_id UUID: {cleaned!r}", code="invalid_run_id") from exc


def sanitize_artifact_filename(raw_name: str, *, fallback: str = "artifact.png") -> str:
    """Produce a clean basename for Content-Disposition and platform uploads."""
    base = PurePosixPath(str(raw_name or "").replace("\\", "/")).name.strip()
    if not base or base in (".", ".."):
        return fallback
    cleaned = SAFE_FILENAME_CHARS_RE.sub("_", base).strip("._")
    if not cleaned:
        return fallback
    suffix = Path(base).suffix.lower()
    if suffix and not cleaned.lower().endswith(suffix):
        cleaned = f"{cleaned}{suffix}"
    return cleaned[:120]


def _normalize_strict_relative_parts(raw_rel_path: str) -> tuple[str, ...]:
    cleaned = str(raw_rel_path or "").strip()
    if not cleaned:
        raise DataTaskArtifactError("Artifact path is empty")
    if "\x00" in cleaned:
        raise DataTaskArtifactError("Artifact path contains null byte")
    if "://" in cleaned or cleaned.startswith(("http:", "https:", "file:", "data:")):
        raise DataTaskArtifactError("URLs are not allowed in artifact paths", code="url_rejected")
    if "\\" in cleaned or cleaned.startswith("/") or cleaned.startswith("~"):
        raise DataTaskArtifactError("Absolute or non-POSIX artifact path is forbidden")
    if len(cleaned) >= 2 and cleaned[1] == ":":
        raise DataTaskArtifactError("Drive-prefixed artifact path is forbidden")

    posix = PurePosixPath(cleaned)
    parts = posix.parts
    if not parts:
        raise DataTaskArtifactError("Artifact path has no components")
    for part in parts:
        if not part or part in (".", ".."):
            raise DataTaskArtifactError("Path traversal segment is forbidden", code="path_traversal")
    return tuple(parts)


def _detect_validated_image_mime(data: bytes, filename: str, *, max_bytes: int = MAX_NOTIFICATION_ARTIFACT_BYTES) -> str:
    if not data:
        raise DataTaskArtifactError("Artifact file is empty", code="artifact_empty")
    if len(data) > max_bytes:
        raise DataTaskArtifactError(
            f"Artifact exceeds maximum size ({len(data)} > {max_bytes} bytes)",
            code="artifact_too_large",
        )

    ext = Path(filename).suffix.lower()
    expected_mime = ALLOWED_IMAGE_EXTENSIONS.get(ext)
    if expected_mime is None:
        raise DataTaskArtifactError(
            f"Unsupported artifact file extension: {ext or '<none>'}",
            code="unsupported_media_type",
        )

    actual_mime: str | None = None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        actual_mime = "image/png"
    elif data.startswith(b"\xff\xd8\xff"):
        actual_mime = "image/jpeg"
    elif data.startswith((b"GIF87a", b"GIF89a")):
        actual_mime = "image/gif"
    elif len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        actual_mime = "image/webp"

    if actual_mime is None or actual_mime != expected_mime:
        raise DataTaskArtifactError(
            f"Artifact bytes do not match declared image format ({expected_mime})",
            code="unsupported_media_type",
        )
    return actual_mime


def _text_artifact_suffixes(job_key: str) -> frozenset[str]:
    """Return the non-image suffixes the job's manifest ``text_attachments`` allows. Unknown jobs get none."""
    entry = find_manifest_entry(job_key)
    return frozenset(entry.text_attachments) if entry is not None else frozenset()


def _detect_validated_artifact_mime(
    data: bytes,
    filename: str,
    *,
    max_bytes: int = MAX_NOTIFICATION_ARTIFACT_BYTES,
    text_suffixes: frozenset[str] | set[str] | None = None,
) -> str:
    """Byte-check images. ``.md`` / ``.txt`` are accepted only when ``text_suffixes`` names them."""
    ext = Path(filename).suffix.lower()
    allowed_text = frozenset(text_suffixes or ())
    if ext in allowed_text and ext in {".md", ".txt"}:
        if not data:
            raise DataTaskArtifactError("Artifact file is empty", code="artifact_empty")
        if len(data) > max_bytes:
            raise DataTaskArtifactError(
                f"Artifact exceeds maximum size ({len(data)} > {max_bytes} bytes)",
                code="artifact_too_large",
            )
        if ext == ".txt":
            return PLAIN_TEXT_ARTIFACT_MIME
        return MARKDOWN_ARTIFACT_MIME
    return _detect_validated_image_mime(data, filename, max_bytes=max_bytes)


def _safe_read_contained_regular_file(
    base_dir: Path,
    relative_path: str,
    *,
    max_bytes: int = MAX_NOTIFICATION_ARTIFACT_BYTES,
    reject_base_symlink: bool = True,
) -> bytes:
    """Open and read ``relative_path`` under ``base_dir`` without following symlinks on any segment.

    Opens the leaf with ``O_NONBLOCK`` so FIFOs or special nodes cannot block ``open(2)``
    before ``fstat`` rejects non-regular descriptors.
    """
    norm_rel = "/".join(_normalize_strict_relative_parts(relative_path))
    try:
        data = safe_read_contained_regular_bytes(
            base_dir,
            norm_rel,
            max_bytes=max_bytes,
            reject_base_symlink=reject_base_symlink,
            allow_missing=False,
            too_large_code="artifact_too_large",
            empty_code="artifact_empty",
            nonregular_code="unsupported_media_type",
        )
    except SafeFsError as exc:
        raise DataTaskArtifactError(str(exc), code=exc.code) from exc
    if data is None:
        raise DataTaskArtifactError("Artifact file not found", code="artifact_missing")
    return data


def _atomic_write_snapshot_file(
    run_artifacts_dir: Path,
    rel_dest: str,
    content: bytes,
    *,
    anchor_dir: Path | None = None,
    _token_supplier: Callable[[], str] | None = None,
    _on_dir_verified: Callable[[], None] | None = None,
    _on_before_publish: Callable[..., None] | None = None,
    _write_chunk_fn: Callable[[int, memoryview], int] | None = None,
) -> Path:
    """Atomically publish ``rel_dest`` inside ``run_artifacts_dir`` via verified ``dir_fd``s."""
    try:
        norm_rel = "/".join(_normalize_strict_relative_parts(rel_dest))
    except DataTaskArtifactError as exc:
        raise DataTaskNotificationPrepError(str(exc), code=exc.code) from exc
    try:
        return safe_atomic_write_bytes(
            run_artifacts_dir,
            norm_rel,
            content,
            anchor_dir=anchor_dir,
            reject_base_symlink=True,
            mode=0o600,
            _token_supplier=_token_supplier,
            _on_dir_verified=_on_dir_verified,
            _on_before_publish=_on_before_publish,
            _write_chunk_fn=_write_chunk_fn,
        )
    except SafeFsError as exc:
        raise DataTaskNotificationPrepError(str(exc), code=exc.code) from exc


# ---------------------------------------------------------------------------
# T27 (asia-leverage-crossview-daily) deterministic Card 2.0 & chart capture
# ---------------------------------------------------------------------------


def _resolve_t27_workspace_rel_chart_path(raw_marker_path: str, workspace_dir: Path) -> str:
    cleaned = str(raw_marker_path or "").strip()
    if not cleaned:
        raise DataTaskNotificationPrepError("Empty IMG: marker path in T27 report")
    if "://" in cleaned or cleaned.startswith(("http:", "https:", "file:", "data:")):
        raise DataTaskNotificationPrepError(
            "URL markers are not allowed in T27 report",
            code="url_rejected",
        )

    ws_posix = workspace_dir.as_posix().rstrip("/")
    candidates_to_strip = [CONTAINER_WORKSPACE_PREFIX]
    if ws_posix and ws_posix not in candidates_to_strip:
        candidates_to_strip.append(ws_posix)

    rel_candidate = cleaned
    for prefix in candidates_to_strip:
        prefix_slash = f"{prefix}/"
        if cleaned.startswith(prefix_slash):
            rel_candidate = cleaned[len(prefix_slash) :]
            break

    if rel_candidate.startswith("/"):
        raise DataTaskNotificationPrepError(
            f"T27 chart path escapes workspace root: {cleaned!r}",
            code="path_traversal",
        )

    parts = _normalize_strict_relative_parts(rel_candidate)
    return "/".join(parts)


def prepare_t27_run_outbox(
    markdown_text: str,
    *,
    workspace_dir: Path,
    run_artifacts_dir: Path,
    redactor: SecretRedactor | None = None,
) -> dict[str, Any]:
    """Render ``asia-leverage-crossview-daily`` Markdown into Card 2.0 and snapshot all 4 charts."""
    effective_md = redactor.redact_text(markdown_text) if redactor is not None else str(markdown_text or "")
    if not effective_md.strip():
        raise DataTaskNotificationPrepError("T27 Markdown output is empty")

    if MARKDOWN_LOCAL_IMAGE_RE.search(effective_md):
        raise DataTaskNotificationPrepError(
            "Local Markdown image links are forbidden in T27 output",
            code="local_markdown_image_forbidden",
        )

    # Parse sections in order and verify CN -> KR -> JP -> TW each carry their chart marker.
    sections: list[tuple[str | None, list[str]]] = []
    current_heading: str | None = None
    current_lines: list[str] = []
    for raw_line in effective_md.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("## "):
            if current_heading is not None or current_lines:
                sections.append((current_heading, current_lines))
            current_heading = stripped[3:].strip()
            current_lines = []
        else:
            current_lines.append(raw_line)
    if current_heading is not None or current_lines:
        sections.append((current_heading, current_lines))

    all_img_markers: list[tuple[int, str]] = []
    for sec_idx, (_heading, sec_lines) in enumerate(sections):
        for ln in sec_lines:
            s_ln = ln.strip()
            if s_ln.startswith("IMG:"):
                all_img_markers.append((sec_idx, s_ln[4:].strip()))

    if len(all_img_markers) != len(T27_EXPECTED_CHARTS):
        raise DataTaskNotificationPrepError(
            f"T27 requires exactly {len(T27_EXPECTED_CHARTS)} IMG: chart markers, found {len(all_img_markers)}"
        )

    prev_sec_idx = -1
    snapshot_entries: list[dict[str, Any]] = []
    marker_replacements: dict[int, tuple[str, str]] = {}

    for expected_idx, (market_code, expected_filename, heading_keywords) in enumerate(T27_EXPECTED_CHARTS):
        sec_idx, raw_marker_path = all_img_markers[expected_idx]
        if sec_idx <= prev_sec_idx:
            raise DataTaskNotificationPrepError(
                f"T27 chart marker {expected_filename} is not placed in its own ordered market section"
            )
        sec_heading = (sections[sec_idx][0] or "").lower()
        if not any(kw in sec_heading for kw in heading_keywords):
            raise DataTaskNotificationPrepError(
                f"T27 section {sections[sec_idx][0]!r} does not match expected {market_code.upper()} market order"
            )
        prev_sec_idx = sec_idx

        rel_chart_path = _resolve_t27_workspace_rel_chart_path(raw_marker_path, workspace_dir)
        actual_basename = PurePosixPath(rel_chart_path).name
        if actual_basename != expected_filename:
            raise DataTaskNotificationPrepError(
                f"T27 expected chart {expected_filename} for {market_code.upper()}, got {actual_basename!r}"
            )

        try:
            chart_bytes = _safe_read_contained_regular_file(
                workspace_dir,
                rel_chart_path,
                reject_base_symlink=False,
            )
        except DataTaskArtifactError as exc:
            raise DataTaskNotificationPrepError(
                f"T27 required chart {expected_filename} failed validation: {exc}",
                code=exc.code,
            ) from exc

        mime_type = _detect_validated_image_mime(chart_bytes, expected_filename)
        digest = hashlib.sha256(chart_bytes).hexdigest()
        run_rel_dest = f"images/t27_{expected_idx}_{expected_filename}"
        _atomic_write_snapshot_file(run_artifacts_dir, run_rel_dest, chart_bytes)

        artifact_id = f"card0-img{expected_idx}"
        marker_replacements[expected_idx] = (raw_marker_path, run_rel_dest)
        snapshot_entries.append(
            {
                "artifact_id": artifact_id,
                "placeholder": run_rel_dest,
                "path": run_rel_dest,
                "filename": expected_filename,
                "mime_type": mime_type,
                "size_bytes": len(chart_bytes),
                "sha256": digest,
            }
        )

    # Rewrite IMG: lines in exact occurrence order so local host paths never enter card JSON.
    rewritten_lines: list[str] = []
    marker_cursor = 0
    for raw_line in effective_md.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("IMG:"):
            _, run_rel_dest = marker_replacements[marker_cursor]
            marker_cursor += 1
            rewritten_lines.append(f"IMG:{run_rel_dest}")
        else:
            rewritten_lines.append(raw_line)
    rewritten_md = "\n".join(rewritten_lines)

    title = extract_markdown_h1_title(effective_md, "亚洲四地杠杆/拥挤度监控")
    cards = markdown_to_card_chunks(markdown=rewritten_md, title=title)

    img_nodes = [
        node
        for card_item in cards
        for node in _collect_card_img_placeholders(card_item)
    ]
    if len(img_nodes) != len(T27_EXPECTED_CHARTS):
        raise DataTaskNotificationPrepError(
            f"Rendered T27 Card 2.0 expected {len(T27_EXPECTED_CHARTS)} image placeholders, got {len(img_nodes)}"
        )
    for idx, node in enumerate(img_nodes):
        expected_placeholder = snapshot_entries[idx]["placeholder"]
        if node.get("path") != expected_placeholder:
            raise DataTaskNotificationPrepError("Rendered T27 Card 2.0 placeholder order mismatch")

    if any(_card_contains_raw_img_marker(card_item) for card_item in cards):
        raise DataTaskNotificationPrepError("Unresolved raw IMG: marker remained in rendered T27 card")

    by_placeholder = {entry["placeholder"]: entry for entry in snapshot_entries}
    feishu_cards_out: list[dict[str, Any]] = []
    for card_item in cards:
        card_placeholders = _collect_card_img_placeholders(card_item)
        card_images = [
            by_placeholder[node["path"]]
            for node in card_placeholders
            if isinstance(node.get("path"), str) and node["path"] in by_placeholder
        ]
        feishu_cards_out.append({"card": card_item, "images": card_images})

    outbox: dict[str, Any] = {
        "summary": title,
        "feishu_cards": feishu_cards_out,
    }
    if redactor is not None:
        redacted_val = redactor.redact_value(outbox)
        if isinstance(redacted_val, dict):
            return redacted_val
    return outbox


def is_t27_outbox_prepared(outbox: Mapping[str, Any] | None) -> bool:
    """Return ``True`` when ``outbox`` already carries T27's finalized ``feishu_cards`` snapshot."""
    if not isinstance(outbox, Mapping):
        return False
    cards = outbox.get("feishu_cards")
    return isinstance(cards, list) and len(cards) > 0 and isinstance(cards[0], Mapping)


# ---------------------------------------------------------------------------
# Delivery plan construction & bounded artifact reading
# ---------------------------------------------------------------------------


def _collect_card_img_placeholders(node: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(node, dict):
        if node.get("tag") == "__img__":
            found.append(node)
        else:
            for val in node.values():
                found.extend(_collect_card_img_placeholders(val))
    elif isinstance(node, list):
        for item in node:
            found.extend(_collect_card_img_placeholders(item))
    return found


def _card_contains_raw_img_marker(node: Any) -> bool:
    if isinstance(node, dict):
        if node.get("tag") == "markdown":
            content = str(node.get("content") or "")
            for line in content.splitlines():
                if line.strip().startswith("IMG:"):
                    return True
            if MARKDOWN_LOCAL_IMAGE_RE.search(content):
                return True
        for val in node.values():
            if _card_contains_raw_img_marker(val):
                return True
    elif isinstance(node, list):
        for item in node:
            if _card_contains_raw_img_marker(item):
                return True
    return False


def _upgrade_card_envelope_if_needed(raw_card: Mapping[str, Any]) -> dict[str, Any]:
    card = copy.deepcopy(dict(raw_card))
    if card.get("schema") != "2.0" and "elements" in card and "body" not in card:
        return {
            "schema": "2.0",
            "config": {"wide_screen_mode": True, "update_multi": True},
            "header": card.get("header", {}),
            "body": {
                "direction": "vertical",
                "vertical_spacing": "8px",
                "elements": card.get("elements", []),
            },
        }
    return card


def prepare_run_outbox_image_metadata(
    raw_outbox: Mapping[str, Any] | None,
    *,
    run_artifacts_dir: Path,
    job_key: str = "",
) -> dict[str, Any] | None:
    """Validate staged report images and persist `size_bytes` and `sha256` before run success is committed.

    Preserves card structure, schema, fields, table rows, image order, placeholders, and report text.
    Validates any already-supplied byte counts or digests against the actual staged image bytes and
    rejects malformed or mismatched supplied metadata rather than overwriting it.
    """
    text_suffixes = _text_artifact_suffixes(job_key)
    if raw_outbox is None:
        return None
    if not isinstance(raw_outbox, Mapping):
        raise DataTaskNotificationPrepError(
            "Run outbox payload must be a JSON object",
            code="invalid_notification_payload",
        )
    if not raw_outbox:
        return {}

    prepared: dict[str, Any] = copy.deepcopy(dict(raw_outbox))

    raw_feishu_cards = prepared.get("feishu_cards")
    if raw_feishu_cards is not None:
        if not isinstance(raw_feishu_cards, list) or not raw_feishu_cards:
            raise DataTaskNotificationPrepError(
                "feishu_cards must be a non-empty list",
                code="invalid_notification_payload",
            )
        for card_idx, entry in enumerate(raw_feishu_cards):
            if not isinstance(entry, Mapping) or not isinstance(entry.get("card"), Mapping):
                raise DataTaskNotificationPrepError(
                    f"feishu_cards[{card_idx}] is missing a valid card object",
                    code="invalid_notification_payload",
                )
            raw_images = entry.get("images")
            if raw_images is None:
                continue
            if not isinstance(raw_images, list):
                raise DataTaskNotificationPrepError(
                    f"feishu_cards[{card_idx}].images must be a list",
                    code="invalid_notification_payload",
                )
            for img_idx, img_entry in enumerate(raw_images):
                if not isinstance(img_entry, Mapping):
                    raise DataTaskNotificationPrepError(
                        f"feishu_cards[{card_idx}].images[{img_idx}] must be an object",
                        code="invalid_notification_payload",
                    )
                ph = str(img_entry.get("placeholder") or "").strip()
                rel_p = str(img_entry.get("path") or "").strip()
                if not ph or not rel_p:
                    raise DataTaskNotificationPrepError(
                        "Card image entry requires placeholder and run-relative path",
                        code="artifact_invalid",
                    )
                try:
                    norm_rel = "/".join(_normalize_strict_relative_parts(rel_p))
                    data = _safe_read_contained_regular_file(run_artifacts_dir, norm_rel)
                    fname = sanitize_artifact_filename(
                        str(img_entry.get("filename") or PurePosixPath(norm_rel).name)
                    )
                    _detect_validated_image_mime(data, fname)
                except DataTaskNotificationError as exc:
                    raise DataTaskNotificationPrepError(str(exc), code=exc.code) from exc

                actual_size = len(data)
                actual_sha256 = hashlib.sha256(data).hexdigest()

                if "size_bytes" in img_entry and img_entry.get("size_bytes") is not None:
                    raw_sz = img_entry.get("size_bytes")
                    if isinstance(raw_sz, bool):
                        raise DataTaskNotificationPrepError(
                            "Supplied image size_bytes is invalid",
                            code="artifact_size_invalid",
                        )
                    try:
                        supplied_size = int(raw_sz)
                    except (TypeError, ValueError) as exc:
                        raise DataTaskNotificationPrepError(
                            "Supplied image size_bytes is invalid",
                            code="artifact_size_invalid",
                        ) from exc
                    if supplied_size <= 0:
                        raise DataTaskNotificationPrepError(
                            "Supplied image size_bytes must be positive",
                            code="artifact_size_invalid",
                        )
                    if supplied_size != actual_size:
                        raise DataTaskNotificationPrepError(
                            f"Supplied image size_bytes mismatch: expected {supplied_size}, got {actual_size}",
                            code="artifact_size_mismatch",
                        )

                if "sha256" in img_entry and img_entry.get("sha256") is not None:
                    raw_sha = img_entry.get("sha256")
                    if not isinstance(raw_sha, str):
                        raise DataTaskNotificationPrepError(
                            "Supplied image sha256 is invalid",
                            code="artifact_sha256_invalid",
                        )
                    supplied_sha = raw_sha.strip().lower()
                    if not SHA256_HEX_RE.match(supplied_sha):
                        raise DataTaskNotificationPrepError(
                            "Supplied image sha256 is malformed",
                            code="artifact_sha256_invalid",
                        )
                    if supplied_sha != actual_sha256:
                        raise DataTaskNotificationPrepError(
                            "Supplied image sha256 does not match staged image bytes",
                            code="artifact_sha256_mismatch",
                        )

                img_entry["size_bytes"] = actual_size
                img_entry["sha256"] = actual_sha256

    raw_items = prepared.get("items")
    if raw_items is not None:
        if not isinstance(raw_items, list) or not raw_items:
            raise DataTaskNotificationPrepError(
                "items must be a non-empty list",
                code="invalid_notification_payload",
            )
        for pos, item_obj in enumerate(raw_items):
            if not isinstance(item_obj, Mapping):
                raise DataTaskNotificationPrepError(
                    f"items[{pos}] must be an object",
                    code="invalid_notification_payload",
                )
            raw_media = item_obj.get("media")
            has_media = isinstance(raw_media, str) and bool(raw_media.strip())
            if not has_media:
                continue
            try:
                norm_rel = "/".join(_normalize_strict_relative_parts(str(raw_media).strip()))
                data = _safe_read_contained_regular_file(run_artifacts_dir, norm_rel)
                preferred = item_obj.get("filename")
                raw_name = preferred if isinstance(preferred, str) and preferred.strip() else PurePosixPath(norm_rel).name
                fname = sanitize_artifact_filename(str(raw_name))
                _detect_validated_artifact_mime(data, fname, text_suffixes=text_suffixes)
            except DataTaskNotificationError as exc:
                raise DataTaskNotificationPrepError(str(exc), code=exc.code) from exc

            actual_size = len(data)
            actual_sha256 = hashlib.sha256(data).hexdigest()

            if "chart_bytes" in item_obj and item_obj.get("chart_bytes") is not None:
                raw_sz = item_obj.get("chart_bytes")
                if isinstance(raw_sz, bool):
                    raise DataTaskNotificationPrepError(
                        "Supplied item chart_bytes is invalid",
                        code="artifact_size_invalid",
                    )
                try:
                    supplied_size = int(raw_sz)
                except (TypeError, ValueError) as exc:
                    raise DataTaskNotificationPrepError(
                        "Supplied item chart_bytes is invalid",
                        code="artifact_size_invalid",
                    ) from exc
                if supplied_size <= 0:
                    raise DataTaskNotificationPrepError(
                        "Supplied item chart_bytes must be positive",
                        code="artifact_size_invalid",
                    )
                if supplied_size != actual_size:
                    raise DataTaskNotificationPrepError(
                        f"Supplied item chart_bytes mismatch: expected {supplied_size}, got {actual_size}",
                        code="artifact_size_mismatch",
                    )

            if "chart_sha256" in item_obj and item_obj.get("chart_sha256") is not None:
                raw_sha = item_obj.get("chart_sha256")
                if not isinstance(raw_sha, str):
                    raise DataTaskNotificationPrepError(
                        "Supplied item chart_sha256 is invalid",
                        code="artifact_sha256_invalid",
                    )
                supplied_sha = raw_sha.strip().lower()
                if not SHA256_HEX_RE.match(supplied_sha):
                    raise DataTaskNotificationPrepError(
                        "Supplied item chart_sha256 is malformed",
                        code="artifact_sha256_invalid",
                    )
                if supplied_sha != actual_sha256:
                    raise DataTaskNotificationPrepError(
                        "Supplied item chart_sha256 does not match staged image bytes",
                        code="artifact_sha256_mismatch",
                    )

            item_obj["chart_bytes"] = actual_size
            item_obj["chart_sha256"] = actual_sha256

    return prepared


def _validate_and_register_run_artifact(
    *,
    artifact_id: str,
    rel_path: str,
    run_artifacts_dir: Path,
    expected_size_bytes: int | None = None,
    expected_sha256: str | None = None,
    preferred_filename: str | None = None,
    placeholder: str | None = None,
    text_suffixes: frozenset[str] | set[str] | None = None,
) -> tuple[PlanArtifactDescriptor, InternalArtifactRef]:
    if not ARTIFACT_ID_RE.match(artifact_id):
        raise DataTaskArtifactError(f"Invalid artifact_id: {artifact_id!r}")

    norm_rel = "/".join(_normalize_strict_relative_parts(rel_path))
    data = _safe_read_contained_regular_file(run_artifacts_dir, norm_rel)
    filename = sanitize_artifact_filename(preferred_filename or PurePosixPath(norm_rel).name)
    mime_type = _detect_validated_artifact_mime(data, filename, text_suffixes=text_suffixes)
    actual_size = len(data)
    actual_sha256 = hashlib.sha256(data).hexdigest()

    if expected_size_bytes is None:
        raise DataTaskArtifactError(
            f"Artifact {artifact_id} is missing persisted size_bytes metadata",
            code="artifact_metadata_missing",
        )
    if isinstance(expected_size_bytes, bool):
        raise DataTaskArtifactError(
            "Recorded artifact size_bytes is invalid",
            code="artifact_size_invalid",
        )
    try:
        exp_size = int(expected_size_bytes)
    except (TypeError, ValueError) as exc:
        raise DataTaskArtifactError(
            "Recorded artifact size_bytes is invalid",
            code="artifact_size_invalid",
        ) from exc
    if exp_size <= 0:
        raise DataTaskArtifactError(
            "Recorded artifact size_bytes must be positive",
            code="artifact_size_invalid",
        )
    if actual_size != exp_size:
        raise DataTaskArtifactError(
            f"Artifact size mismatch for {artifact_id}: expected {exp_size}, got {actual_size}",
            code="artifact_size_mismatch",
        )

    if expected_sha256 is None:
        raise DataTaskArtifactError(
            f"Artifact {artifact_id} is missing persisted sha256 metadata",
            code="artifact_metadata_missing",
        )
    if not isinstance(expected_sha256, str):
        raise DataTaskArtifactError(
            "Recorded artifact sha256 is invalid",
            code="artifact_sha256_invalid",
        )
    exp_sha = expected_sha256.strip().lower()
    if not SHA256_HEX_RE.match(exp_sha):
        raise DataTaskArtifactError(
            "Recorded artifact sha256 is malformed",
            code="artifact_sha256_invalid",
        )
    if actual_sha256 != exp_sha:
        raise DataTaskArtifactError(
            f"Artifact sha256 mismatch for {artifact_id}",
            code="artifact_sha256_mismatch",
        )

    descriptor = PlanArtifactDescriptor(
        artifact_id=artifact_id,
        filename=filename,
        mime_type=mime_type,
        size_bytes=exp_size,
        sha256=exp_sha,
        placeholder=placeholder,
    )
    internal_ref = InternalArtifactRef(
        artifact_id=artifact_id,
        rel_path=norm_rel,
        filename=filename,
        mime_type=mime_type,
        size_bytes=exp_size,
        sha256=exp_sha,
    )
    return descriptor, internal_ref


def _discord_mirror_route(
    raw_outbox: Mapping[str, Any],
    run_artifacts_dir: Path,
    snapshot_rel: str,
) -> tuple[bool, list[str]]:
    """Return whether the task's Discord copy is usable, and its targets.

    ``snapshot_rel`` is the snapshot the task's manifest ``discord_mirror`` declares.
    When that snapshot exists, its targets are the only targets (an empty or
    unreadable list means none), and ``skipped`` true makes it unusable. Only
    when there is no snapshot at all do the writeback spec targets stand, so a
    real mirror target still fails closed inside the mirror plan.
    """
    spec = raw_outbox.get("delivery_writeback")
    skipped = isinstance(spec, Mapping) and spec.get("mirror_skipped") is True
    snapshot_path = run_artifacts_dir / snapshot_rel
    if not (snapshot_path.exists() or snapshot_path.is_symlink()):
        raw_targets = spec.get("targets") if isinstance(spec, Mapping) else None
        targets = (
            [str(item).strip() for item in raw_targets if str(item or "").strip()]
            if isinstance(raw_targets, list)
            else []
        )
        return (not skipped) and bool(targets), targets
    try:
        data = _safe_read_contained_regular_file(run_artifacts_dir, snapshot_rel)
        raw = json.loads(data.decode("utf-8"))
    except (OSError, DataTaskNotificationError, ValueError):
        raw = None
    targets: list[str] = []
    if isinstance(raw, dict):
        if raw.get("skipped") is True:
            skipped = True
        file_targets = raw.get("targets")
        if isinstance(file_targets, list):
            targets = [str(item).strip() for item in file_targets if str(item or "").strip()]
    return (not skipped) and bool(targets), targets


def discord_mirror_targets(
    job_key: str,
    raw_outbox: Mapping[str, Any] | None,
    run_artifacts_dir: Path,
) -> list[str]:
    """Targets of the Discord copy ``job_key`` declares; empty when there is no usable copy."""
    snapshot_rel = discord_mirror_snapshot(job_key)
    if not snapshot_rel:
        return []
    outbox = raw_outbox if isinstance(raw_outbox, Mapping) else {}
    usable, targets = _discord_mirror_route(outbox, run_artifacts_dir, snapshot_rel)
    return targets if usable else []


def discord_mirror_plan_target(
    job_key: str,
    raw_outbox: Mapping[str, Any] | None,
    run_artifacts_dir: Path,
) -> str | None:
    """First snapshotted Discord target, or ``None`` when there is no usable copy."""
    if not isinstance(raw_outbox, Mapping):
        return None
    targets = discord_mirror_targets(job_key, raw_outbox, run_artifacts_dir)
    return targets[0] if targets else None


def _discord_mirror_applies(
    raw_outbox: Mapping[str, Any],
    run_artifacts_dir: Path,
    snapshot_rel: str,
    delivery_target: str | None,
) -> bool:
    """True only when this delivery target is one recorded by the mirror snapshot."""
    target = str(delivery_target or "").strip()
    if not target:
        return False
    usable, targets = _discord_mirror_route(raw_outbox, run_artifacts_dir, snapshot_rel)
    return usable and target in targets


def _build_discord_mirror_plan(
    *,
    run_id: str,
    job_key: str,
    run_artifacts_dir: Path,
    snapshot_rel: str,
) -> ResolvedDataTaskPlan:
    """Discord copy of the main message, using only the snapshotted messages."""
    data = _safe_read_contained_regular_file(run_artifacts_dir, snapshot_rel)
    try:
        raw = json.loads(data.decode("utf-8"))
    except ValueError as exc:
        raise DataTaskNotificationError("Discord mirror snapshot is not JSON") from exc
    if not isinstance(raw, dict):
        raise DataTaskNotificationError("Discord mirror snapshot is not an object")
    if raw.get("skipped") is True:
        raise DataTaskNotificationError(
            "Discord mirror was skipped for this run",
            code="mirror_skipped",
        )
    messages = raw.get("messages")
    if not isinstance(messages, list) or not messages:
        raise DataTaskNotificationError("Discord mirror has no snapshotted messages")
    artifacts_by_id: dict[str, InternalArtifactRef] = {}
    plan_items: list[DataTaskDeliveryItem] = []
    for index, text in enumerate(messages):
        if not isinstance(text, str) or not text:
            raise DataTaskNotificationError(f"Discord mirror message {index} is empty")
        plan_items.append(DataTaskDeliveryItem(item_index=index, kind="text", text=text))
    images = raw.get("images") or []
    if not isinstance(images, list):
        raise DataTaskNotificationError("Discord mirror images must be a list")
    next_index = len(plan_items)
    for image in images:
        if not isinstance(image, Mapping):
            raise DataTaskNotificationError("Discord mirror image entry is invalid")
        artifact_id = f"item{next_index}-media0"
        desc, iref = _validate_and_register_run_artifact(
            artifact_id=artifact_id,
            rel_path=str(image.get("rel") or ""),
            run_artifacts_dir=run_artifacts_dir,
            expected_size_bytes=image.get("size_bytes"),
            expected_sha256=image.get("sha256"),
            preferred_filename=str(image.get("filename") or "") or None,
        )
        artifacts_by_id[artifact_id] = iref
        plan_items.append(
            DataTaskDeliveryItem(
                item_index=next_index,
                kind="text_and_file",
                text="",
                artifact=desc,
            )
        )
        next_index += 1
    return ResolvedDataTaskPlan(
        run_id=run_id,
        job_key=job_key,
        items=tuple(plan_items),
        artifacts_by_id=artifacts_by_id,
    )


def build_data_task_delivery_plan(
    *,
    run_id: str,
    job_key: str,
    raw_outbox: Mapping[str, Any] | None,
    run_artifacts_dir: Path,
    delivery_platform: str | None = None,
    delivery_target: str | None = None,
) -> ResolvedDataTaskPlan:
    """Validate persisted report payload and artifacts for ``run_id`` into an immutable plan."""
    norm_run_id = normalize_run_uuid(run_id)
    cleaned_job_key = str(job_key or "").strip()
    if not cleaned_job_key:
        raise DataTaskNotificationError("job_key is required")
    if not isinstance(raw_outbox, Mapping) or not raw_outbox:
        raise DataTaskNotificationError("Run has no persisted notification outbox payload", code="empty_payload")

    mirror_snapshot = (
        discord_mirror_snapshot(cleaned_job_key)
        if str(delivery_platform or "").strip().lower() == "discord"
        else None
    )
    if mirror_snapshot and _discord_mirror_applies(
        raw_outbox, run_artifacts_dir, mirror_snapshot, delivery_target
    ):
        return _build_discord_mirror_plan(
            run_id=norm_run_id,
            job_key=cleaned_job_key,
            run_artifacts_dir=run_artifacts_dir,
            snapshot_rel=mirror_snapshot,
        )

    if cleaned_job_key == T27_JOB_KEY and not is_t27_outbox_prepared(raw_outbox):
        raise DataTaskNotificationPrepError(
            "T27 run outbox was not finalized into Card 2.0 with immutable chart snapshots"
        )

    artifacts_by_id: dict[str, InternalArtifactRef] = {}
    plan_items: list[DataTaskDeliveryItem] = []

    # Format 1: feishu_cards: [{card, images, chat_id?}] (T13, T52, T54, finalized T27)
    raw_feishu_cards = raw_outbox.get("feishu_cards")
    if raw_feishu_cards is not None:
        if not isinstance(raw_feishu_cards, list) or not raw_feishu_cards:
            raise DataTaskNotificationError("feishu_cards must be a non-empty list")

        for card_idx, entry in enumerate(raw_feishu_cards):
            if not isinstance(entry, Mapping) or not isinstance(entry.get("card"), Mapping):
                raise DataTaskNotificationError(f"feishu_cards[{card_idx}] is missing a valid card object")
            card_copy = _upgrade_card_envelope_if_needed(entry["card"])
            if _card_contains_raw_img_marker(card_copy):
                raise DataTaskNotificationError("Card contains raw IMG: or local image links")

            raw_images = entry.get("images") or []
            if not isinstance(raw_images, list):
                raise DataTaskNotificationError(f"feishu_cards[{card_idx}].images must be a list")

            image_map_by_placeholder: dict[str, Mapping[str, Any]] = {}
            for img_entry in raw_images:
                if not isinstance(img_entry, Mapping):
                    raise DataTaskNotificationError("Invalid image mapping entry in feishu_cards")
                ph = str(img_entry.get("placeholder") or "").strip()
                rel_p = str(img_entry.get("path") or "").strip()
                if not ph or not rel_p:
                    raise DataTaskArtifactError("Card image entry requires placeholder and run-relative path")
                if ph in image_map_by_placeholder and image_map_by_placeholder[ph].get("path") != rel_p:
                    raise DataTaskArtifactError(f"Conflicting artifact paths for placeholder {ph!r}")
                image_map_by_placeholder[ph] = img_entry

            placeholder_nodes = _collect_card_img_placeholders(card_copy)
            if not placeholder_nodes and image_map_by_placeholder:
                raise DataTaskArtifactError("Card declares staged images that do not match any __img__ element")

            item_descriptors: list[PlanArtifactDescriptor] = []
            placeholder_to_wire: dict[str, PlanArtifactDescriptor] = {}
            next_img_idx = 0

            for node in placeholder_nodes:
                orig_ph = str(node.get("path") or "").strip()
                if not orig_ph or orig_ph not in image_map_by_placeholder:
                    raise DataTaskArtifactError(
                        "Unresolved __img__ placeholder in Feishu card",
                        code="unresolved_placeholder",
                    )
                if orig_ph not in placeholder_to_wire:
                    img_meta = image_map_by_placeholder[orig_ph]
                    artifact_id = f"card{card_idx}-img{next_img_idx}"
                    next_img_idx += 1
                    wire_placeholder = f"artifact:{artifact_id}"
                    preferred_name = str(
                        img_meta.get("filename")
                        or node.get("alt")
                        or PurePosixPath(str(img_meta.get("path") or "")).name
                    )
                    desc, iref = _validate_and_register_run_artifact(
                        artifact_id=artifact_id,
                        rel_path=str(img_meta.get("path") or ""),
                        run_artifacts_dir=run_artifacts_dir,
                        expected_size_bytes=img_meta.get("size_bytes"),
                        expected_sha256=img_meta.get("sha256"),
                        preferred_filename=preferred_name,
                        placeholder=wire_placeholder,
                    )
                    artifacts_by_id[artifact_id] = iref
                    placeholder_to_wire[orig_ph] = desc
                    item_descriptors.append(desc)

                matched_desc = placeholder_to_wire[orig_ph]
                node["path"] = matched_desc.placeholder

            if len(placeholder_to_wire) != len(image_map_by_placeholder):
                raise DataTaskArtifactError(
                    "Staged card image entry was not referenced by any __img__ placeholder",
                    code="unresolved_placeholder",
                )

            plan_items.append(
                DataTaskDeliveryItem(
                    item_index=card_idx,
                    kind="feishu_card",
                    card=card_copy,
                    images=tuple(item_descriptors),
                )
            )

        return ResolvedDataTaskPlan(
            run_id=norm_run_id,
            job_key=cleaned_job_key,
            items=tuple(plan_items),
            artifacts_by_id=artifacts_by_id,
        )

    # Format 2: Ordered items: [{index, text, media, chart_bytes, chart_sha256, ...}] (T26)
    raw_items = raw_outbox.get("items")
    if raw_items is not None:
        if not isinstance(raw_items, list) or not raw_items:
            raise DataTaskNotificationError("items must be a non-empty list")

        indexed_entries: list[tuple[int, Mapping[str, Any]]] = []
        seen_indices: set[int] = set()
        for pos, raw_item in enumerate(raw_items):
            if not isinstance(raw_item, Mapping):
                raise DataTaskNotificationError(f"items[{pos}] must be an object")
            raw_idx = raw_item.get("index", pos)
            try:
                idx_val = int(raw_idx)
            except (TypeError, ValueError) as exc:
                raise DataTaskNotificationError(f"items[{pos}].index must be an integer") from exc
            if idx_val < 0 or idx_val in seen_indices:
                raise DataTaskNotificationError(f"Invalid or duplicate item index: {idx_val}")
            seen_indices.add(idx_val)
            indexed_entries.append((idx_val, raw_item))

        indexed_entries.sort(key=lambda pair: pair[0])
        if [idx for idx, _ in indexed_entries] != list(range(len(indexed_entries))):
            raise DataTaskNotificationError("Ordered items must have contiguous 0-based indices")

        if cleaned_job_key == T26_JOB_KEY and len(indexed_entries) != 2:
            raise DataTaskNotificationError(
                f"T26 ({T26_JOB_KEY}) requires exactly 2 ordered text/chart items, got {len(indexed_entries)}"
            )

        for ordered_idx, (_, item_obj) in enumerate(indexed_entries):
            item_text = str(item_obj.get("text") or "").strip()
            raw_media = item_obj.get("media")
            has_media = isinstance(raw_media, str) and bool(raw_media.strip())

            keep_exact_text = (
                item_obj.get("preserve_exact_text") is True
                or raw_outbox.get("preserve_exact_text") is True
            )
            if keep_exact_text:
                item_text = str(item_obj.get("text") or "")

            if cleaned_job_key == T26_JOB_KEY:
                if not item_text.strip():
                    raise DataTaskNotificationError(f"T26 item {ordered_idx} has empty text")
                if not has_media:
                    raise DataTaskArtifactError(f"T26 item {ordered_idx} is missing required chart media")
                if item_obj.get("chart_bytes") is None or item_obj.get("chart_sha256") is None:
                    raise DataTaskArtifactError(
                        f"T26 item {ordered_idx} is missing chart_bytes or chart_sha256 metadata"
                    )

            if MARKDOWN_LOCAL_IMAGE_RE.search(item_text):
                raise DataTaskNotificationError("Local Markdown image links are forbidden in item text")

            if has_media:
                artifact_id = f"item{ordered_idx}-media0"
                preferred_name = item_obj.get("filename")
                desc, iref = _validate_and_register_run_artifact(
                    artifact_id=artifact_id,
                    rel_path=str(raw_media).strip(),
                    run_artifacts_dir=run_artifacts_dir,
                    expected_size_bytes=item_obj.get("chart_bytes"),
                    expected_sha256=item_obj.get("chart_sha256"),
                    preferred_filename=preferred_name if isinstance(preferred_name, str) and preferred_name.strip() else None,
                    text_suffixes=_text_artifact_suffixes(cleaned_job_key),
                )
                artifacts_by_id[artifact_id] = iref
                plan_items.append(
                    DataTaskDeliveryItem(
                        item_index=ordered_idx,
                        kind="text_and_file",
                        text=item_text,
                        artifact=desc,
                    )
                )
            else:
                if not item_text.strip():
                    raise DataTaskNotificationError(f"Item {ordered_idx} has neither text nor media")
                plan_items.append(
                    DataTaskDeliveryItem(
                        item_index=ordered_idx,
                        kind="text",
                        text=item_text,
                    )
                )

        return ResolvedDataTaskPlan(
            run_id=norm_run_id,
            job_key=cleaned_job_key,
            items=tuple(plan_items),
            artifacts_by_id=artifacts_by_id,
        )

    # Format 3: Single card or plain/markdown text outbox
    raw_single_card = raw_outbox.get("card")
    text_val = ""
    exact_text = raw_outbox.get("text") if raw_outbox.get("preserve_exact_text") is True else None
    if isinstance(exact_text, str) and exact_text.strip():
        text_val = exact_text
    else:
        for text_key in ("feishu_message", "message", "text", "summary"):
            candidate = raw_outbox.get(text_key)
            if isinstance(candidate, str) and candidate.strip():
                text_val = candidate.strip()
                break

    if isinstance(raw_single_card, Mapping):
        card_copy = _upgrade_card_envelope_if_needed(raw_single_card)
        if _collect_card_img_placeholders(card_copy):
            raise DataTaskArtifactError(
                "Single card contains unresolved __img__ placeholder",
                code="unresolved_placeholder",
            )
        if _card_contains_raw_img_marker(card_copy):
            raise DataTaskNotificationError("Single card contains raw IMG: or local image links")
        plan_items.append(
            DataTaskDeliveryItem(
                item_index=0,
                kind="feishu_card",
                text=text_val,
                card=card_copy,
                images=(),
            )
        )
        return ResolvedDataTaskPlan(
            run_id=norm_run_id,
            job_key=cleaned_job_key,
            items=tuple(plan_items),
            artifacts_by_id=artifacts_by_id,
        )

    if not text_val:
        raise DataTaskNotificationError("Outbox contains no deliverable card, items, or text", code="empty_payload")
    for line in text_val.splitlines():
        if line.strip().startswith("IMG:"):
            raise DataTaskNotificationError("Raw IMG: marker cannot be sent as plain text")
    if MARKDOWN_LOCAL_IMAGE_RE.search(text_val):
        raise DataTaskNotificationError("Local Markdown image links cannot be sent")

    plan_items.append(
        DataTaskDeliveryItem(
            item_index=0,
            kind="text",
            text=text_val,
        )
    )
    return ResolvedDataTaskPlan(
        run_id=norm_run_id,
        job_key=cleaned_job_key,
        items=tuple(plan_items),
        artifacts_by_id=artifacts_by_id,
    )


def read_validated_run_artifact(
    *,
    run_id: str,
    artifact_id: str,
    plan: ResolvedDataTaskPlan,
    run_artifacts_dir: Path,
) -> ValidatedArtifactBytes:
    """Safely read bounded bytes for ``artifact_id`` from ``plan`` under ``.dalton-runs/<run_id>/``."""
    norm_run_id = normalize_run_uuid(run_id)
    if norm_run_id != plan.run_id:
        raise DataTaskArtifactError("Cross-run artifact access is forbidden", code="cross_run_denied")

    cleaned_id = str(artifact_id or "").strip()
    if not ARTIFACT_ID_RE.match(cleaned_id):
        raise DataTaskArtifactError("Invalid artifact_id format", code="artifact_invalid")

    ref = plan.artifacts_by_id.get(cleaned_id)
    if ref is None:
        raise DataTaskArtifactNotFoundError(f"Artifact {cleaned_id!r} is not part of run {norm_run_id}")

    data = _safe_read_contained_regular_file(run_artifacts_dir, ref.rel_path)
    mime_type = _detect_validated_artifact_mime(
        data, ref.filename, text_suffixes=_text_artifact_suffixes(plan.job_key),
    )
    actual_size = len(data)
    actual_sha256 = hashlib.sha256(data).hexdigest()

    if mime_type != ref.mime_type:
        raise DataTaskArtifactError("Artifact MIME type changed since plan validation", code="artifact_changed")
    if actual_size != ref.size_bytes:
        raise DataTaskArtifactError(
            f"Artifact size changed since plan validation: expected {ref.size_bytes}, got {actual_size}",
            code="artifact_size_mismatch",
        )
    if actual_sha256 != ref.sha256:
        raise DataTaskArtifactError(
            "Artifact sha256 changed since plan validation",
            code="artifact_sha256_mismatch",
        )

    return ValidatedArtifactBytes(
        artifact_id=cleaned_id,
        content=data,
        mime_type=mime_type,
        filename=ref.filename,
        size_bytes=actual_size,
        sha256=actual_sha256,
    )
