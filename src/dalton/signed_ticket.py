"""Sign and verify the short HMAC tickets the server hands out (upload relay, transcription, download).

Wire format, unchanged from the three hand-written copies it replaces so tickets
already issued keep verifying across a deploy::

    b64url(canonical JSON payload) "." b64url(HMAC-SHA256(key, <payload segment as ASCII>))

``purpose`` is stored as the payload's ``typ`` claim, so a ticket minted for one
use is refused by another even if two callers ever shared a key. Each caller
derives its own domain-separated key; this module never reads secrets itself.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import re
import time
from collections.abc import Mapping
from typing import Any

_B64URL_RE = re.compile(r"\A[A-Za-z0-9_-]+\Z")


def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    """Strict unpadded base64url decode; raises ``ValueError`` on any other input."""
    if not isinstance(text, str) or not _B64URL_RE.fullmatch(text):
        raise ValueError("not base64url")
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except binascii.Error as exc:
        raise ValueError("not base64url") from exc


def _mac(key: bytes, payload_b64: str) -> bytes:
    return hmac.new(key, payload_b64.encode("ascii"), hashlib.sha256).digest()


def sign(payload: Mapping[str, Any], *, key: bytes, purpose: str) -> str:
    """Return a signed ticket for ``payload`` (which must carry an integer ``exp``)."""
    if not key or not purpose:
        raise ValueError("signed ticket needs a key and a purpose")
    body = {**payload, "typ": purpose}
    payload_b64 = b64url_encode(
        json.dumps(body, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode(
            "utf-8"
        )
    )
    return f"{payload_b64}.{b64url_encode(_mac(key, payload_b64))}"


def verify(
    token: str,
    *,
    key: bytes,
    purpose: str,
    now: int | None = None,
    grace_s: int = 0,
) -> dict[str, Any] | None:
    """Return the claims of a valid, unexpired ticket for ``purpose``; ``None`` otherwise.

    Valid while ``now < exp + grace_s``. ``exp`` must be a JSON integer (not a bool,
    float, ``Infinity`` or ``NaN``).
    """
    if not key or not purpose:
        return None
    parts = str(token or "").strip().split(".")
    if len(parts) != 2:
        return None
    payload_b64, sig_b64 = parts
    try:
        supplied = b64url_decode(sig_b64)
        raw = b64url_decode(payload_b64)
    except ValueError:
        return None
    if not hmac.compare_digest(supplied, _mac(key, payload_b64)):
        return None
    try:
        claims = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    if not isinstance(claims, dict) or claims.get("typ") != purpose:
        return None
    exp = claims.get("exp")
    if not isinstance(exp, int) or isinstance(exp, bool):
        return None
    now_ts = int(time.time()) if now is None else int(now)
    if now_ts >= exp + grace_s:
        return None
    return claims


def peek_purpose(token: str | None) -> str | None:
    """Return the unverified ``typ`` of a ticket-shaped token (for routing only, never trust)."""
    parts = str(token or "").strip().split(".")
    if len(parts) != 2 or not parts[1]:
        return None
    try:
        claims = json.loads(b64url_decode(parts[0]).decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    typ = claims.get("typ") if isinstance(claims, dict) else None
    return typ if isinstance(typ, str) else None
