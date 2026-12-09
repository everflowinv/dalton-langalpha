"""Object-key root segments written by Dalton and upstream code (single source of truth).

Stdlib only. Each bucket role writes under a fixed set of top-level key segments
(after the configured ``*_KEY_PREFIX``). Share redaction, share-media URL parsing
and per-bucket sensitive-prefix lists all derive from the tuples below.
"""

from __future__ import annotations

PRIVATE_MEDIA_ROOT = "private-media"

# Upstream media roots (legacy top-level, or nested under ``private-media/``).
UPSTREAM_MEDIA_ROOTS: tuple[str, ...] = ("response-images", "attachments", "widgets")

MAIN_BUCKET_KEY_ROOTS: tuple[str, ...] = (
    PRIVATE_MEDIA_ROOT,
    "blobs",
    "uploads",
    "provenance",
    "memo",
    "user-skills",
    "org-library",
    *UPSTREAM_MEDIA_ROOTS,
)

CHAT_UPLOAD_BUCKET_KEY_ROOTS: tuple[str, ...] = (
    PRIVATE_MEDIA_ROOT,
    "channel-snapshots",
    "chat-uploads",
)

ASR_BUCKET_KEY_ROOTS: tuple[str, ...] = ("transcriptions", "uploads")

ALL_STORAGE_KEY_ROOTS: tuple[str, ...] = tuple(
    dict.fromkeys(MAIN_BUCKET_KEY_ROOTS + CHAT_UPLOAD_BUCKET_KEY_ROOTS + ASR_BUCKET_KEY_ROOTS)
)


def with_trailing_slash(roots: tuple[str, ...]) -> tuple[str, ...]:
    """Return ``roots`` as ``"<root>/"`` prefixes (for ``str.startswith`` checks)."""
    return tuple(f"{r}/" for r in roots)
