"""The grant a member's page carries to a members-only link's bearerless routes.

A members-only link is opened by its metadata route, which knows the viewer
from their session. Everything the page then loads (a thread's replay and
files, a file's frames) is fetched with no bearer, as a visitor's is, so the
metadata route hands a member a grant bound to the link and to them, and
every later request is judged again from it: the link still opens to members
and the viewer still is one (``share_audience.admits_member``).

A thread grant stands where the link's token stands in every path:
``t1.<token>.<viewer>.<exp>.<sig>``. A file grant stands where a visitor's
artifact grant stands: ``f1.<code>.<artifact>.<revision>.<seq>.<viewer>.<exp>.<sig>``.
Each has its own key (migration 138), so neither reads as the other or as any
older grant.
"""

from __future__ import annotations

import base64  # DALTON-HOOK(external-share-guard)
import posixpath  # DALTON-HOOK(external-share-guard)
import re
from dataclasses import dataclass

from src.server.services.signed_grants import COUNT, GrantCodec

#: An hour, renewed by the page before it runs out; a removed member's grant
#: is refused at once anyway, since membership is read on every request.
TTL_SECONDS = 3600
# DALTON-HOOK(external-share-guard): HTML preview serve grant lasts 10 min; PDF loopback render grant is shorter
SERVE_GRANT_TTL_SECONDS = 10 * 60
PDF_SERVE_GRANT_TTL_SECONDS = 2 * 60


class MemberGrantError(Exception):
    """The presented grant opens nothing."""


# Thread tokens: link codes (12) and the base64url tokens from before them (22).
_THREAD_TOKEN = re.compile(r"[0-9A-Za-z_-]{12,64}")
_SHARE_CODE = re.compile(r"[0-9A-Za-z]{12}")
_ARTIFACT_ID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
)
#: A user id as it can stand in a grant: no dots, which separate its parts.
VIEWER = re.compile(r"[0-9A-Za-z_-]{1,255}")

_THREAD = GrantCodec(
    key_name="member_share_grant",
    version="t1",
    claim_patterns=(_THREAD_TOKEN, VIEWER),
    error=MemberGrantError,
    label="member thread grant",
)
# DALTON-HOOK(external-share-guard): file-serve-only member grant scoped to an HTML file's directory (rejected outside scope and on replay/non-serve routes)
_SCOPE_DIR = re.compile(r"[0-9A-Za-z_-]{1,2048}")


def scope_dir_for_file(file_path: str) -> str:
    """Canonical workspace-relative directory containing ``file_path`` (``""`` for workspace root)."""
    # DALTON-HOOK(external-share-guard): preserve whitespace in path segments so dirs differing only by spaces stay distinct
    raw = (file_path or "").replace("\\", "/")
    if not raw or "\x00" in raw:
        raise MemberGrantError("invalid serve scope path")
    stripped = raw.strip("/")
    if not stripped or ".." in stripped.split("/"):
        raise MemberGrantError("invalid serve scope path")
    norm = posixpath.normpath(stripped)
    if not norm or norm in (".", "..") or norm.startswith(("/", "../")):
        raise MemberGrantError("invalid serve scope path")
    parent = posixpath.dirname(norm)
    return "" if parent in ("", ".") else parent


def _normalize_scope_dir(scope_dir: str) -> str:
    # DALTON-HOOK(external-share-guard): preserve whitespace in directory names (never strip()) so trailing/leading spaces do not widen scope
    raw = (scope_dir or "").replace("\\", "/")
    if not raw or raw == ".":
        return ""
    if "\x00" in raw or raw.startswith("/") or raw.endswith("/"):
        raise MemberGrantError("invalid serve scope directory")
    if ".." in raw.split("/"):
        raise MemberGrantError("invalid serve scope directory")
    norm = posixpath.normpath(raw)
    if norm in ("", "."):
        return ""
    if norm == ".." or norm.startswith(("/", "../")):
        raise MemberGrantError("invalid serve scope directory")
    return norm


def _encode_scope_dir(scope_dir: str) -> str:
    normalized = _normalize_scope_dir(scope_dir)
    payload = (normalized or ".").encode("utf-8")
    encoded = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    if not _SCOPE_DIR.fullmatch(encoded):
        raise MemberGrantError("serve scope directory too long")
    return encoded


def _decode_scope_dir(encoded: str) -> str:
    if not _SCOPE_DIR.fullmatch(encoded):
        raise MemberGrantError("malformed member thread serve grant")
    padded = encoded + ("=" * ((4 - len(encoded) % 4) % 4))
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
    except Exception:
        raise MemberGrantError("malformed member thread serve grant") from None
    if raw == ".":
        return ""
    normalized = _normalize_scope_dir(raw)
    if normalized != raw:
        raise MemberGrantError("malformed member thread serve grant")
    return normalized


class _SharedKeyGrantCodec(GrantCodec):
    async def _signing_key(self) -> bytes:
        if self._key is not None:
            return self._key
        return await _THREAD._signing_key()


_THREAD_SERVE = _SharedKeyGrantCodec(
    key_name="member_share_grant",
    version="tf1",
    claim_patterns=(_THREAD_TOKEN, VIEWER, _SCOPE_DIR),
    error=MemberGrantError,
    label="member thread serve grant",
)
_FILE = GrantCodec(
    key_name="artifact_member_grant",
    version="f1",
    claim_patterns=(_SHARE_CODE, _ARTIFACT_ID, COUNT, COUNT, VIEWER),
    error=MemberGrantError,
    label="member file grant",
)


def can_hold(viewer_id: str) -> bool:
    """Whether a user id fits in a grant; one that does not is never minted
    one, and so is answered as a non-member."""
    return VIEWER.fullmatch(viewer_id) is not None


@dataclass(frozen=True)
class ThreadGrant:
    token: str
    share_token: str
    viewer_id: str
    expires_at: int


def is_thread_grant(value: str) -> bool:
    return _THREAD.claims_token(value)


async def mint_thread_grant(share_token: str, viewer_id: str) -> ThreadGrant:
    token, expires_at = await _THREAD.mint((share_token, viewer_id), ttl=TTL_SECONDS)
    return ThreadGrant(token, share_token, viewer_id, expires_at)


async def verify_thread_grant(value: str) -> ThreadGrant:
    (share_token, viewer_id), expires_at = await _THREAD.verify(value)
    return ThreadGrant(value, share_token, viewer_id, expires_at)


# DALTON-HOOK(external-share-guard): dedicated directory-scoped file-serve-only grant helpers for HTML iframe preview
@dataclass(frozen=True)
class ThreadServeGrant:
    token: str
    share_token: str
    viewer_id: str
    scope_dir: str
    expires_at: int

    def contains(self, relative_path: str) -> bool:
        if not relative_path:
            return False
        if not self.scope_dir:
            return True
        return relative_path == self.scope_dir or relative_path.startswith(
            f"{self.scope_dir}/"
        )


def is_thread_serve_grant(value: str) -> bool:
    return _THREAD_SERVE.claims_token(value)


async def mint_thread_serve_grant(
    share_token: str,
    viewer_id: str,
    *,
    scope_dir: str,
    ttl: int = SERVE_GRANT_TTL_SECONDS,
    now: int | None = None,
) -> ThreadServeGrant:
    normalized_scope = _normalize_scope_dir(scope_dir)
    encoded_scope = _encode_scope_dir(normalized_scope)
    token, expires_at = await _THREAD_SERVE.mint(
        (share_token, viewer_id, encoded_scope), ttl=ttl, now=now
    )
    return ThreadServeGrant(token, share_token, viewer_id, normalized_scope, expires_at)


async def verify_thread_serve_grant(
    value: str, *, now: int | None = None
) -> ThreadServeGrant:
    (share_token, viewer_id, encoded_scope), expires_at = await _THREAD_SERVE.verify(
        value, now=now
    )
    scope_dir = _decode_scope_dir(encoded_scope)
    return ThreadServeGrant(value, share_token, viewer_id, scope_dir, expires_at)


@dataclass(frozen=True)
class FileGrant:
    token: str
    code: str
    artifact_id: str
    revision: int
    seq: int
    viewer_id: str
    expires_at: int


def is_file_grant(value: str) -> bool:
    return _FILE.claims_token(value)


async def mint_file_grant(
    code: str, artifact_id: str, *, revision: int, seq: int, viewer_id: str
) -> FileGrant:
    token, expires_at = await _FILE.mint(
        (code, artifact_id, str(revision), str(seq), viewer_id), ttl=TTL_SECONDS
    )
    return FileGrant(token, code, artifact_id, revision, seq, viewer_id, expires_at)


async def verify_file_grant(value: str) -> FileGrant:
    (code, artifact_id, revision, seq, viewer_id), expires_at = await _FILE.verify(
        value
    )
    return FileGrant(
        value, code, artifact_id, int(revision), int(seq), viewer_id, expires_at
    )
