"""Deterministic data-task report delivery plans and safe artifact reads.

Constructs validated, secret-redacted delivery plans from persisted run artifacts under
``.dalton-runs/<run_id>/`` without loading OpenClaw configuration or invoking external tools.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import copy
from dataclasses import dataclass, field
import hashlib
import json
import logging
from pathlib import Path, PurePosixPath
import re
from typing import Any
from uuid import UUID

import yaml

from src.dalton.channels.feishu.cards import _upgrade_card_envelope_if_needed
from src.dalton.data_jobs.manifest import (
    DataTaskManifestEntry,
    OutboxContractDecl,
    discord_mirror_snapshot,
    find_manifest_entry,
)
from src.dalton.data_jobs.safe_fs import (
    SafeFsError,
    safe_atomic_write_bytes,
    safe_read_contained_regular_bytes,
)


MAX_NOTIFICATION_ARTIFACT_BYTES = 20 * 1024 * 1024  # 20 MiB hard ceiling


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

logger = logging.getLogger(__name__)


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
    entry = safe_find_manifest_entry(job_key)
    return frozenset(entry.text_attachments) if entry is not None else frozenset()


def safe_find_manifest_entry(job_key: str) -> DataTaskManifestEntry | None:
    """Return the manifest entry for ``job_key``, or ``None`` if absent or unreadable.

    Delivery checks and backend supplemental preparation read the currently deployed
    manifest; deployment updates the manifest and code together and restarts the
    process. A manifest that fails to load must not block unrelated runs or delivery
    plans (see ``test_bad_manifest_does_not_block_a_feishu_text_plan``), so it reads
    as undeclared and logs a warning.
    """
    try:
        return find_manifest_entry(job_key)
    except (OSError, yaml.YAMLError, ValueError):
        logger.warning(
            "Failed to load data-task manifest while checking %s",
            job_key,
            exc_info=True,
        )
        return None


def _outbox_contract(job_key: str) -> OutboxContractDecl | None:
    """Return the manifest ``outbox_contract`` for ``job_key``, or ``None``."""
    entry = safe_find_manifest_entry(job_key)
    return entry.outbox_contract if entry is not None else None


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


def is_feishu_cards_outbox(outbox: Mapping[str, Any] | None) -> bool:
    """Return ``True`` when ``outbox`` already carries a non-empty ``feishu_cards`` card list.

    Checks only the payload shape (each entry has a ``card`` mapping). Task-specific
    rules such as chart count, section order, and snapshot verification stay in the
    task's message builder.
    """
    if not isinstance(outbox, Mapping):
        return False
    cards = outbox.get("feishu_cards")
    return (
        isinstance(cards, list)
        and len(cards) > 0
        and all(
            isinstance(entry, Mapping) and isinstance(entry.get("card"), Mapping)
            for entry in cards
        )
    )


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


def validate_feishu_cards_outbox(
    raw_outbox: Mapping[str, Any],
    *,
    run_artifacts_dir: Path,
) -> tuple[list[DataTaskDeliveryItem], dict[str, InternalArtifactRef]]:
    """Validate ``raw_outbox['feishu_cards']`` cards, ``__img__`` placeholders, and staged artifacts."""
    raw_feishu_cards = raw_outbox.get("feishu_cards")
    if not isinstance(raw_feishu_cards, list) or not raw_feishu_cards:
        raise DataTaskNotificationError("feishu_cards must be a non-empty list")

    artifacts_by_id: dict[str, InternalArtifactRef] = {}
    plan_items: list[DataTaskDeliveryItem] = []

    for card_idx, entry in enumerate(raw_feishu_cards):
        if not isinstance(entry, Mapping) or not isinstance(entry.get("card"), Mapping):
            raise DataTaskNotificationError(
                f"feishu_cards[{card_idx}] is missing a valid card object"
            )
        card_copy = _upgrade_card_envelope_if_needed(entry["card"])
        if _card_contains_raw_img_marker(card_copy):
            raise DataTaskNotificationError("Card contains raw IMG: or local image links")

        raw_images = entry.get("images") or []
        if not isinstance(raw_images, list):
            raise DataTaskNotificationError(
                f"feishu_cards[{card_idx}].images must be a list"
            )

        image_map_by_placeholder: dict[str, Mapping[str, Any]] = {}
        for img_entry in raw_images:
            if not isinstance(img_entry, Mapping):
                raise DataTaskNotificationError(
                    "Invalid image mapping entry in feishu_cards"
                )
            ph = str(img_entry.get("placeholder") or "").strip()
            rel_p = str(img_entry.get("path") or "").strip()
            if not ph or not rel_p:
                raise DataTaskArtifactError(
                    "Card image entry requires placeholder and run-relative path"
                )
            if (
                ph in image_map_by_placeholder
                and image_map_by_placeholder[ph].get("path") != rel_p
            ):
                raise DataTaskArtifactError(
                    f"Conflicting artifact paths for placeholder {ph!r}"
                )
            image_map_by_placeholder[ph] = img_entry

        placeholder_nodes = _collect_card_img_placeholders(card_copy)
        if not placeholder_nodes and image_map_by_placeholder:
            raise DataTaskArtifactError(
                "Card declares staged images that do not match any __img__ element"
            )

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

    return plan_items, artifacts_by_id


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

    outbox_contract = _outbox_contract(cleaned_job_key)
    if (
        outbox_contract is not None
        and outbox_contract.format == "feishu_cards"
        and not is_feishu_cards_outbox(raw_outbox)
    ):
        raise DataTaskNotificationPrepError(
            f"{cleaned_job_key} run outbox was not finalized into feishu_cards"
        )

    artifacts_by_id: dict[str, InternalArtifactRef] = {}
    plan_items: list[DataTaskDeliveryItem] = []

    # Format 1: feishu_cards: [{card, images, chat_id?}]
    if raw_outbox.get("feishu_cards") is not None:
        plan_items, artifacts_by_id = validate_feishu_cards_outbox(
            raw_outbox,
            run_artifacts_dir=run_artifacts_dir,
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

        items_contract = (
            outbox_contract
            if outbox_contract is not None and outbox_contract.format == "items"
            else None
        )
        if (
            items_contract is not None
            and items_contract.item_count is not None
            and len(indexed_entries) != items_contract.item_count
        ):
            raise DataTaskNotificationError(
                f"{cleaned_job_key} requires exactly {items_contract.item_count} ordered items, "
                f"got {len(indexed_entries)}"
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

            if items_contract is not None and items_contract.items_need_text_and_media:
                if not item_text.strip():
                    raise DataTaskNotificationError(
                        f"{cleaned_job_key} item {ordered_idx} has empty text"
                    )
                if not has_media:
                    raise DataTaskArtifactError(
                        f"{cleaned_job_key} item {ordered_idx} is missing required chart media"
                    )
                if (
                    item_obj.get("chart_bytes") is None
                    or item_obj.get("chart_sha256") is None
                ):
                    raise DataTaskArtifactError(
                        f"{cleaned_job_key} item {ordered_idx} is missing chart_bytes or chart_sha256 metadata"
                    )

            if MARKDOWN_LOCAL_IMAGE_RE.search(item_text):
                raise DataTaskNotificationError(
                    "Local Markdown image links are forbidden in item text"
                )

            if has_media:
                artifact_id = f"item{ordered_idx}-media0"
                preferred_name = item_obj.get("filename")
                desc, iref = _validate_and_register_run_artifact(
                    artifact_id=artifact_id,
                    rel_path=str(raw_media).strip(),
                    run_artifacts_dir=run_artifacts_dir,
                    expected_size_bytes=item_obj.get("chart_bytes"),
                    expected_sha256=item_obj.get("chart_sha256"),
                    preferred_filename=preferred_name
                    if isinstance(preferred_name, str) and preferred_name.strip()
                    else None,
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
                    raise DataTaskNotificationError(
                        f"Item {ordered_idx} has neither text nor media"
                    )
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
