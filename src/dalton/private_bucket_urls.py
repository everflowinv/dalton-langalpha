"""Private-bucket browser URL containment & share-token log redaction helpers.

Browsers access stored media and large workspace files through authenticated
backend routes rather than direct object-storage URLs:

- Workspace file downloads (``download_link.py``) always return ``None`` so
  ``/files/download-url`` issues a 60-second HMAC ``dl_token`` (for ``> 8 MiB``
  files) or streams via ``/files/download``.
- Sandbox image capture (``harness.agent.middleware.image_capture`` and
  ``server.services.persistence.image_capture``) uploads private snapshots
  under ``private-media/response-images/...`` (preserving ``/tmp`` images and
  pre-overwrite snapshots) and records an internal ``private-media/...``
  reference, which AU1 controlled media routes rewrite to
  ``/api/v1/threads/{id}/media/{token}`` or
  ``/api/v1/public/shared/{share_token}/media/{ref}`` on replay and live
  ``run_end``.
- Attachment history metadata (``server.utils.multimodal_context``) uploads
  inline attachments under ``private-media/attachments/...`` and records
  ``object_key`` (plus ``attachment_id`` for staged uploads), which AU1
  controlled media routes verify and rewrite to authenticated backend media
  URLs on replay.
"""

from __future__ import annotations

import re
from collections.abc import MutableMapping
from typing import Any
from urllib.parse import quote

# Matches share tokens carried in request paths and /og-meta?path=... queries:
# - /api/v1/public/shared/<token>(/...)?
# - /s/<token>(/...)? and /a/<token>(/...)? (standalone target, after whitespace/quote, or after scheme://host)
# - ?path=/s/<token>, &path=/a/<token>, and percent-encoded %2Fs%2F<token> / %2Fa%2F<token>
_PUBLIC_SHARED_API_TOKEN_RE = re.compile(
    r"(/+api/v1/public/shared/+)([^/?#\s\"'<>]+)",
    re.IGNORECASE,
)
_SHARE_PAGE_PATH_TOKEN_RE = re.compile(
    r"(^|[\s\"'<(]|https?://[^/?#\s\"'<>]+)(/+(?:s|a)/+)([^/?#\s\"'<>]+)",
    re.IGNORECASE,
)
_OG_META_PATH_TOKEN_RE = re.compile(
    r"([?&]path=(?:/+|%2[fF])(?:s|a)(?:/+|%2[fF]))([^/?&#\s\"'<>]+)",
    re.IGNORECASE,
)


def format_captured_image_ref(key: str) -> str:
    """Return the percent-encoded private key ref for a captured sandbox image.

    Stores the logical object key (e.g.
    ``private-media/response-images/<thread>/<sha16>/<file>``) without any
    bucket host or ``/storage/`` prefix. AU1 controlled media routes verify and
    rewrite this ref to ``/api/v1/threads/{id}/media/{token}`` or
    ``/api/v1/public/shared/{share_token}/media/{ref}``.
    """
    cleaned = str(key or "").strip().lstrip("/")
    return quote(cleaned, safe="/")


def attach_private_attachment_ref(
    meta: MutableMapping[str, Any],
    *,
    object_key: str,
    attachment_id: str | None = None,
) -> MutableMapping[str, Any]:
    """Attach an AU1-verifiable ``object_key`` (and optional ``attachment_id``) to attachment metadata."""
    cleaned_key = str(object_key or "").strip().lstrip("/")
    if not cleaned_key:
        return meta
    meta["object_key"] = cleaned_key
    if attachment_id:
        meta["attachment_id"] = str(attachment_id).strip()
    return meta


def redact_share_token_in_text(value: Any) -> Any:
    """Replace public share tokens in request paths and ``/og-meta?path=`` with ``REDACTED``."""
    if not isinstance(value, str) or not value:
        return value
    cleaned = _PUBLIC_SHARED_API_TOKEN_RE.sub(r"\1REDACTED", value)
    cleaned = _OG_META_PATH_TOKEN_RE.sub(r"\1REDACTED", cleaned)
    cleaned = _SHARE_PAGE_PATH_TOKEN_RE.sub(r"\1\2REDACTED", cleaned)
    return cleaned
