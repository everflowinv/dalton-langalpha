"""Personal Google Mail (Gmail REST API v1) read-only client and shared mail parsing helpers.

Provides:
1. ``GmailPersonalMailClient``: personal OAuth read-only client whose user path is
   permanently locked to ``/gmail/v1/users/me``. Exposes only ``list_labels``,
   ``list_messages``, and ``get_message`` (no send, draft, modify, or delete).
2. ``get_personal_gmail_token``: obtains a fresh personal Gmail OAuth token via
   ``ensure_fresh_access_token`` with ``GOOGLE_GMAIL_MIN_SCOPES``.
3. Shared MIME/HTML/link pure functions reused by both Feishu Mail and Gmail tools:
   ``decode_b64url_bytes``, ``decode_mime_header``, ``html_to_plain_text``,
   ``extract_http_links``, ``extract_body_and_links``, ``normalize_gmail_message``,
   and ``parse_feishu_mail_message``.

Every external HTTP call enforces ``assert_no_advisory_lock_held`` and never
embeds bearer tokens or raw mail bodies in logs or exception messages.
"""

from __future__ import annotations

import base64
import html as html_lib
import logging
import re
from collections.abc import Mapping, Sequence
from email import policy as email_policy
from email.header import decode_header
from email.parser import BytesParser
from email.utils import getaddresses, parseaddr
from html.parser import HTMLParser
from typing import Any, Protocol, runtime_checkable
from urllib.parse import quote

import httpx

from src.dalton.integrations.constants import GOOGLE_GMAIL_MIN_SCOPES
from src.dalton.integrations.feishu_mail import decode_feishu_raw_eml
from src.dalton.integrations.lock_guard import assert_no_advisory_lock_held
from src.dalton.integrations.oauth_clients import GoogleOAuthClientProtocol
from src.dalton.services.user_integrations_oauth import (
    FreshAccessToken,
    ensure_fresh_access_token,
)

logger = logging.getLogger(__name__)

GMAIL_API_V1_BASE = "https://gmail.googleapis.com/gmail/v1"
GMAIL_PERSONAL_USER_ID = "me"

_DEFAULT_TIMEOUT = httpx.Timeout(connect=5.0, read=20.0, write=10.0, pool=5.0)
_MIN_MAX_RESULTS = 1
_MAX_MAX_RESULTS = 100

_BARE_URL_RE = re.compile(r"https?://[^\s<>\"'\u3000]+", re.IGNORECASE)
_TRAILING_URL_PUNCT = ".,;:!?)>）】。，；"
_B64URL_ONLY_RE = re.compile(r"^[A-Za-z0-9_-]+=*$")
_BLOCK_TAGS: frozenset[str] = frozenset(
    {
        "address",
        "article",
        "aside",
        "blockquote",
        "br",
        "dd",
        "div",
        "dl",
        "dt",
        "fieldset",
        "figcaption",
        "figure",
        "footer",
        "form",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "nav",
        "ol",
        "p",
        "pre",
        "section",
        "table",
        "td",
        "th",
        "tr",
        "ul",
    }
)
_SKIP_TAGS: frozenset[str] = frozenset({"head", "style", "script", "noscript"})


class GmailAPIError(RuntimeError):
    """Sanitized error returned by Gmail REST API v1 (never embeds tokens or bodies)."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.reason = reason

    @property
    def is_token_invalid(self) -> bool:
        return self.status_code == 401 or self.reason == "authError"

    @property
    def is_scope_denied(self) -> bool:
        return self.status_code == 403 and self.reason in (
            "insufficientPermissions",
            "forbidden",
            "accessNotConfigured",
            None,
        )

    @property
    def is_not_found(self) -> bool:
        return self.status_code == 404 or self.reason == "notFound"


def _validate_path_segment(value: str, *, field_name: str) -> str:
    cleaned = str(value or "").strip()
    if not cleaned:
        raise ValueError(f"{field_name} is required")
    if any(ch in cleaned for ch in ("/", "\\", "?", "#", "\r", "\n")) or ".." in cleaned:
        raise ValueError(f"{field_name} contains disallowed path characters")
    return cleaned


def _clamp_max_results(max_results: int) -> int:
    try:
        val = int(max_results)
    except (TypeError, ValueError):
        val = 25
    return max(_MIN_MAX_RESULTS, min(val, _MAX_MAX_RESULTS))


def decode_b64url_bytes(raw_b64url: str) -> bytes:
    """Decode a Base64URL string (with or without ``=`` padding) into raw bytes."""
    cleaned = "".join(str(raw_b64url or "").split())
    if not cleaned:
        return b""
    padded = cleaned + ("=" * ((-len(cleaned)) % 4))
    try:
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as exc:
        raise ValueError("Invalid Base64URL mail payload") from exc


def _decode_bytes_with_charset(raw_bytes: bytes, charset: str | None = None) -> str:
    if not raw_bytes:
        return ""
    candidates: list[str] = []
    if charset and charset.strip():
        norm = charset.strip().lower()
        if norm in ("gb2312", "gbk"):
            candidates.append("gb18030")
        candidates.append(norm)
    for fallback in ("utf-8", "gb18030", "latin-1"):
        if fallback not in candidates:
            candidates.append(fallback)
    for enc in candidates:
        try:
            return raw_bytes.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def decode_mime_header(value: str | None) -> str:
    """Decode an RFC 2047 MIME header string cleanly into Unicode text."""
    text = str(value or "").strip()
    if not text:
        return ""
    if "=?" not in text:
        return text
    try:
        parts = decode_header(text)
    except (ValueError, LookupError):
        return text
    chunks: list[str] = []
    for chunk, enc in parts:
        if isinstance(chunk, bytes):
            chunks.append(_decode_bytes_with_charset(chunk, enc))
        else:
            chunks.append(str(chunk))
    return "".join(chunks).strip()


class _HtmlToTextParser(HTMLParser):
    """Stdlib HTML-to-plain-text converter that drops head/style/script and breaks on blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        _ = attrs
        t = tag.lower()
        if t in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth == 0 and t in _BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth == 0 and t in _BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        _ = attrs
        if self._skip_depth == 0 and tag.lower() in _BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._chunks.append(data)

    def get_text(self) -> str:
        raw = "".join(self._chunks)
        raw = html_lib.unescape(raw)
        lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in raw.splitlines()]
        collapsed: list[str] = []
        blank_run = 0
        for line in lines:
            if not line:
                blank_run += 1
                if blank_run == 1 and collapsed:
                    collapsed.append("")
            else:
                blank_run = 0
                collapsed.append(line)
        return "\n".join(collapsed).strip()


def html_to_plain_text(html_content: str) -> str:
    """Convert HTML mail body into normalized plain text using stdlib HTMLParser."""
    if not html_content or not html_content.strip():
        return ""
    parser = _HtmlToTextParser()
    parser.feed(html_content)
    parser.close()
    return parser.get_text()


class _HtmlLinkExtractor(HTMLParser):
    """Stdlib HTMLParser extracting ``<a href="...">`` values (automatically unescaping ``&amp;``)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        for key, val in attrs:
            if key.lower() == "href" and val:
                cleaned = val.strip()
                if cleaned:
                    self.hrefs.append(cleaned)


def _clean_bare_url(url: str) -> str:
    cleaned = url.strip()
    while cleaned and cleaned[-1] in _TRAILING_URL_PUNCT:
        if cleaned[-1] == ")" and cleaned.count("(") >= cleaned.count(")"):
            break
        cleaned = cleaned[:-1]
    return cleaned


def _is_http_url(url: str) -> bool:
    return url.lower().startswith(("http://", "https://"))


def extract_http_links(
    *,
    html_content: str | None = None,
    plain_text: str | None = None,
    max_links: int | None = None,
) -> tuple[list[str], bool]:
    """Extract unique raw HTTP/HTTPS URLs from HTML ``<a href>`` and plain text.

    Preserves first-appearance order and keeps all HTTP/HTTPS links (including
    unsubscribe/tracking links) without filtering.
    Returns ``(links, links_truncated)``.
    """
    ordered: list[str] = []
    seen: set[str] = set()

    def _add(raw_url: str) -> None:
        url = raw_url.strip()
        if not url or not _is_http_url(url):
            return
        if url not in seen:
            seen.add(url)
            ordered.append(url)

    if html_content and html_content.strip():
        parser = _HtmlLinkExtractor()
        parser.feed(html_content)
        parser.close()
        for href in parser.hrefs:
            _add(href)

    if plain_text and plain_text.strip():
        for match in _BARE_URL_RE.finditer(plain_text):
            cleaned = _clean_bare_url(match.group(0))
            _add(cleaned)

    if max_links is not None and max_links >= 0 and len(ordered) > max_links:
        return ordered[:max_links], True
    return ordered, False


def extract_body_and_links(
    *,
    plain_text: str | None = None,
    html_content: str | None = None,
    max_body_chars: int | None = None,
    max_links: int | None = None,
) -> dict[str, Any]:
    """Extract normalized ``body_text`` and raw ``links`` (links always extracted pre-truncation)."""
    raw_plain = (plain_text or "").strip()
    raw_html = (html_content or "").strip()

    full_body = raw_plain if raw_plain else html_to_plain_text(raw_html)
    links, links_truncated = extract_http_links(
        html_content=raw_html or None,
        plain_text=full_body or raw_plain or None,
        max_links=max_links,
    )

    body_truncated = False
    body_text = full_body
    if max_body_chars is not None and max_body_chars >= 0 and len(body_text) > max_body_chars:
        body_text = body_text[:max_body_chars]
        body_truncated = True

    return {
        "body_text": body_text,
        "body_truncated": body_truncated,
        "links": links,
        "links_truncated": links_truncated,
    }


def _extract_email_addr(header_val: str) -> str:
    _name, addr = parseaddr(header_val or "")
    return addr.strip().lower()


def _format_address_list(values: Sequence[str]) -> list[str]:
    out: list[str] = []
    for raw in values:
        decoded = decode_mime_header(raw)
        if not decoded:
            continue
        parsed = getaddresses([decoded])
        if parsed:
            for name, addr in parsed:
                n = name.strip()
                a = addr.strip()
                if n and a:
                    out.append(f"{n} <{a}>")
                elif a:
                    out.append(a)
                elif n:
                    out.append(n)
        else:
            out.append(decoded)
    return out


def _format_feishu_address(entry: Mapping[str, Any] | None) -> tuple[str, str]:
    if not isinstance(entry, Mapping):
        return "", ""
    addr = str(entry.get("mail_address") or entry.get("email") or "").strip()
    name = str(entry.get("name") or "").strip()
    if name and addr:
        return f"{name} <{addr}>", addr.lower()
    return addr or name, addr.lower()


def _maybe_decode_feishu_b64_text(raw_text: str | None, *, is_html: bool = False) -> str:
    text = str(raw_text or "").strip()
    if not text:
        return ""
    if is_html and "<" in text:
        return text
    if not _B64URL_ONLY_RE.match(text) or len(text) < 8:
        return text
    try:
        decoded_bytes = decode_b64url_bytes(text)
        decoded = decoded_bytes.decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return text
    if any(ord(ch) < 32 and ch not in ("\t", "\n", "\r") for ch in decoded):
        return text
    return decoded


def parse_feishu_mail_message(raw_msg: Mapping[str, Any]) -> dict[str, Any]:
    """Parse a normalized Feishu Mail message dict (preferring ``raw`` EML via stdlib BytesParser)."""
    message_id = str(raw_msg.get("message_id") or "").strip()
    subject = str(raw_msg.get("subject") or "").strip()
    head_from_str, head_from_email = _format_feishu_address(raw_msg.get("head_from"))
    internal_date_ms = raw_msg.get("internal_date_ms")
    if isinstance(internal_date_ms, str) and internal_date_ms.strip().isdigit():
        internal_date_ms = int(internal_date_ms.strip())
    elif not isinstance(internal_date_ms, int):
        internal_date_ms = None

    sender = head_from_str
    sender_email = head_from_email
    x_original_from = ""
    to_list: list[str] = []
    cc_list: list[str] = []
    plain_parts: list[str] = []
    html_parts: list[str] = []
    attachments: list[dict[str, str]] = []
    seen_att_names: set[str] = set()

    raw_b64 = raw_msg.get("raw")
    parsed_eml = False
    if isinstance(raw_b64, str) and raw_b64.strip():
        try:
            eml_bytes = decode_feishu_raw_eml(raw_b64)
            if eml_bytes:
                eml = BytesParser(policy=email_policy.default).parsebytes(eml_bytes)
                parsed_eml = True
                eml_from = decode_mime_header(str(eml.get("From") or ""))
                if eml_from:
                    sender = eml_from
                    extracted_addr = _extract_email_addr(eml_from)
                    if extracted_addr:
                        sender_email = extracted_addr
                eml_orig_from = decode_mime_header(str(eml.get("X-Original-From") or ""))
                if eml_orig_from:
                    x_original_from = eml_orig_from
                eml_subject = decode_mime_header(str(eml.get("Subject") or ""))
                if eml_subject:
                    subject = eml_subject
                to_list = _format_address_list(
                    [str(v) for v in (eml.get_all("To") or [])]
                )
                cc_list = _format_address_list(
                    [str(v) for v in (eml.get_all("Cc") or [])]
                )
                for part in eml.walk():
                    if part.is_multipart():
                        continue
                    content_type = str(part.get_content_type() or "").lower()
                    disposition = str(part.get_content_disposition() or "").lower()
                    filename = part.get_filename()
                    if disposition == "attachment" or filename:
                        fname = decode_mime_header(filename) if filename else ""
                        if fname and fname not in seen_att_names:
                            seen_att_names.add(fname)
                            attachments.append(
                                {
                                    "filename": fname,
                                    "mime_type": content_type or "application/octet-stream",
                                }
                            )
                        continue
                    payload = part.get_payload(decode=True)
                    if not isinstance(payload, (bytes, bytearray)):
                        continue
                    text = _decode_bytes_with_charset(bytes(payload), part.get_content_charset())
                    if content_type == "text/plain" and text.strip():
                        plain_parts.append(text)
                    elif content_type == "text/html" and text.strip():
                        html_parts.append(text)
        except (ValueError, LookupError, TypeError):
            parsed_eml = False

    if not parsed_eml or (not plain_parts and not html_parts):
        fallback_plain = _maybe_decode_feishu_b64_text(raw_msg.get("body_plain_text"), is_html=False)
        fallback_html = _maybe_decode_feishu_b64_text(raw_msg.get("body_html"), is_html=True)
        if fallback_plain and not plain_parts:
            plain_parts.append(fallback_plain)
        if fallback_html and not html_parts:
            html_parts.append(fallback_html)

    if not to_list and isinstance(raw_msg.get("to"), list):
        for entry in raw_msg["to"]:
            formatted, _ = _format_feishu_address(entry)
            if formatted:
                to_list.append(formatted)
    if not cc_list and isinstance(raw_msg.get("cc"), list):
        for entry in raw_msg["cc"]:
            formatted, _ = _format_feishu_address(entry)
            if formatted:
                cc_list.append(formatted)

    if isinstance(raw_msg.get("attachments"), list):
        for att in raw_msg["attachments"]:
            if not isinstance(att, Mapping):
                continue
            fname = str(att.get("filename") or "").strip()
            if fname and fname not in seen_att_names:
                seen_att_names.add(fname)
                attachments.append(
                    {
                        "filename": fname,
                        "mime_type": str(att.get("mime_type") or "application/octet-stream"),
                    }
                )

    x_original_from_email = _extract_email_addr(x_original_from)
    sender_emails = list(
        dict.fromkeys(
            addr
            for addr in (sender_email, head_from_email, x_original_from_email)
            if addr
        )
    )
    sender_candidates = [
        candidate
        for candidate in (sender, sender_email, head_from_str, head_from_email, x_original_from)
        if candidate
    ]

    return {
        "message_id": message_id,
        "provider": "feishu",
        "sender": sender,
        "sender_email": sender_email,
        "sender_emails": sender_emails,
        "sender_candidates": sender_candidates,
        "subject": subject,
        "internal_date_ms": internal_date_ms,
        "to": to_list,
        "cc": cc_list,
        "attachments": attachments,
        "body_plain_text": "\n".join(plain_parts).strip(),
        "body_html": "\n".join(html_parts).strip(),
    }


def _extract_charset_from_headers(headers: Sequence[Mapping[str, Any]] | None) -> str | None:
    for hdr in headers or ():
        if str(hdr.get("name") or "").lower() != "content-type":
            continue
        val = str(hdr.get("value") or "")
        match = re.search(r'charset=["\']?([^"\';\s]+)', val, re.IGNORECASE)
        if match:
            return match.group(1).strip()
    return None


def _walk_gmail_payload(
    part: Mapping[str, Any],
    *,
    plain_parts: list[str],
    html_parts: list[str],
    attachments: list[dict[str, str]],
) -> None:
    mime_type = str(part.get("mimeType") or "").lower()
    filename = decode_mime_header(str(part.get("filename") or ""))
    body = part.get("body") if isinstance(part.get("body"), Mapping) else {}
    subparts = part.get("parts")

    if filename:
        attachments.append(
            {
                "filename": filename,
                "mime_type": mime_type or "application/octet-stream",
            }
        )
        return

    if isinstance(subparts, list) and subparts:
        for child in subparts:
            if isinstance(child, Mapping):
                _walk_gmail_payload(
                    child,
                    plain_parts=plain_parts,
                    html_parts=html_parts,
                    attachments=attachments,
                )
        return

    data_b64 = body.get("data")
    if isinstance(data_b64, str) and data_b64.strip():
        try:
            raw_bytes = decode_b64url_bytes(data_b64)
        except ValueError:
            raw_bytes = b""
        if raw_bytes:
            charset = _extract_charset_from_headers(part.get("headers"))
            text = _decode_bytes_with_charset(raw_bytes, charset)
            if mime_type == "text/plain" and text.strip():
                plain_parts.append(text)
            elif mime_type == "text/html" and text.strip():
                html_parts.append(text)


def normalize_gmail_message(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a Gmail REST API v1 ``format="full"`` message resource."""
    message_id = str(raw.get("id") or raw.get("message_id") or "").strip()
    thread_id = str(raw.get("threadId") or raw.get("thread_id") or "").strip() or None
    label_ids = [
        str(lid).strip()
        for lid in (raw.get("labelIds") or raw.get("label_ids") or [])
        if str(lid).strip()
    ]
    raw_date = raw.get("internalDate")
    if raw_date is None:
        raw_date = raw.get("internal_date_ms")
    internal_date_ms: int | None = None
    if raw_date is not None and str(raw_date).strip():
        try:
            val = int(str(raw_date).strip())
            if val > 0:
                internal_date_ms = val * 1000 if val < 10_000_000_000 else val
        except (TypeError, ValueError):
            internal_date_ms = None

    payload = raw.get("payload") if isinstance(raw.get("payload"), Mapping) else {}
    headers_raw = payload.get("headers") if isinstance(payload.get("headers"), list) else []
    headers_by_low: dict[str, list[str]] = {}
    for hdr in headers_raw:
        if not isinstance(hdr, Mapping):
            continue
        hname = str(hdr.get("name") or "").strip().lower()
        hval = str(hdr.get("value") or "").strip()
        if hname and hval:
            headers_by_low.setdefault(hname, []).append(hval)

    sender = decode_mime_header((headers_by_low.get("from") or [""])[0])
    sender_email = _extract_email_addr(sender)
    x_original_from = decode_mime_header((headers_by_low.get("x-original-from") or [""])[0])
    subject = decode_mime_header((headers_by_low.get("subject") or [""])[0])
    to_list = _format_address_list(headers_by_low.get("to") or [])
    cc_list = _format_address_list(headers_by_low.get("cc") or [])

    plain_parts: list[str] = []
    html_parts: list[str] = []
    attachments: list[dict[str, str]] = []
    if payload:
        _walk_gmail_payload(
            payload,
            plain_parts=plain_parts,
            html_parts=html_parts,
            attachments=attachments,
        )

    body_plain = "\n".join(plain_parts).strip()
    body_html = "\n".join(html_parts).strip()
    extracted = extract_body_and_links(
        plain_text=body_plain or None,
        html_content=body_html or None,
    )
    x_original_from_email = _extract_email_addr(x_original_from)
    sender_emails = list(
        dict.fromkeys(
            addr for addr in (sender_email, x_original_from_email) if addr
        )
    )
    sender_candidates = [
        candidate for candidate in (sender, sender_email, x_original_from) if candidate
    ]

    return {
        "message_id": message_id,
        "thread_id": thread_id,
        "provider": "google",
        "label_ids": label_ids,
        "sender": sender,
        "sender_email": sender_email,
        "sender_emails": sender_emails,
        "sender_candidates": sender_candidates,
        "subject": subject,
        "internal_date_ms": internal_date_ms,
        "to": to_list,
        "cc": cc_list,
        "attachments": attachments,
        "body_plain_text": body_plain,
        "body_html": body_html,
        "body_text": extracted["body_text"],
        "links": extracted["links"],
    }


def _extract_gmail_error_reason(payload: Any) -> str | None:
    if not isinstance(payload, Mapping):
        return None
    err = payload.get("error")
    if not isinstance(err, Mapping):
        return None
    errors = err.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], Mapping):
        reason = str(errors[0].get("reason") or "").strip()
        if reason:
            return reason
    status = str(err.get("status") or "").strip()
    return status or None


async def _gmail_http_request(
    *,
    method: str,
    url: str,
    access_token: str,
    operation: str,
    timeout: httpx.Timeout,
    params: Sequence[tuple[str, str]] | Mapping[str, Any] | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    assert_no_advisory_lock_held(f"google_mail.{operation}")
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
    }
    try:
        if http_client is not None:
            resp = await http_client.request(
                method,
                url,
                headers=headers,
                params=params,
                timeout=timeout,
            )
        else:
            async with httpx.AsyncClient(timeout=timeout) as owned:
                resp = await owned.request(
                    method,
                    url,
                    headers=headers,
                    params=params,
                )
    except httpx.HTTPError as exc:
        raise GmailAPIError(
            f"Failed to contact Gmail API ({type(exc).__name__})."
        ) from None

    try:
        payload = resp.json()
    except ValueError:
        raise GmailAPIError(
            f"Gmail API returned non-JSON HTTP {resp.status_code}.",
            status_code=resp.status_code,
        ) from None

    if resp.status_code >= 400:
        reason = _extract_gmail_error_reason(payload)
        reason_part = f" reason={reason}" if reason else ""
        raise GmailAPIError(
            f"Gmail API error (op={operation} status={resp.status_code}{reason_part})",
            status_code=resp.status_code,
            reason=reason,
        )

    return dict(payload) if isinstance(payload, Mapping) else {}


@runtime_checkable
class GmailPersonalMailClientProtocol(Protocol):
    """Injectable protocol for personal read-only Gmail REST API v1 client (``users/me``)."""

    async def list_labels(
        self,
        *,
        access_token: str,
    ) -> list[dict[str, Any]]: ...

    async def list_messages(
        self,
        *,
        access_token: str,
        query: str | None = None,
        label_ids: Sequence[str] | None = None,
        max_results: int = 25,
        page_token: str | None = None,
        include_spam_trash: bool = False,
    ) -> dict[str, Any]: ...

    async def get_message(
        self,
        *,
        access_token: str,
        message_id: str,
        format: str = "full",
    ) -> dict[str, Any]: ...


class GmailPersonalMailClient:
    """Async personal read-only Gmail REST API v1 client locked to ``users/me``.

    Exposes only ``list_labels``, ``list_messages``, and ``get_message``.
    Never sends, drafts, modifies, or deletes mail.
    """

    def __init__(
        self,
        *,
        base_url: str = GMAIL_API_V1_BASE,
        timeout: httpx.Timeout = _DEFAULT_TIMEOUT,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._http_client = http_client

    def _user_url(self, suffix: str) -> str:
        return f"{self._base_url}/users/{GMAIL_PERSONAL_USER_ID}{suffix}"

    async def list_labels(
        self,
        *,
        access_token: str,
    ) -> list[dict[str, Any]]:
        data = await _gmail_http_request(
            method="GET",
            url=self._user_url("/labels"),
            access_token=access_token,
            operation="list_labels",
            timeout=self._timeout,
            http_client=self._http_client,
        )
        raw_labels = data.get("labels") or []
        out: list[dict[str, Any]] = []
        for item in raw_labels:
            if not isinstance(item, Mapping):
                continue
            lid = str(item.get("id") or "").strip()
            name = str(item.get("name") or lid).strip()
            if not lid:
                continue
            out.append(
                {
                    "id": lid,
                    "name": name,
                    "type": str(item.get("type") or "").strip().lower() or None,
                }
            )
        return out

    async def list_messages(
        self,
        *,
        access_token: str,
        query: str | None = None,
        label_ids: Sequence[str] | None = None,
        max_results: int = 25,
        page_token: str | None = None,
        include_spam_trash: bool = False,
    ) -> dict[str, Any]:
        params: list[tuple[str, str]] = [
            ("maxResults", str(_clamp_max_results(max_results))),
        ]
        if query and str(query).strip():
            params.append(("q", str(query).strip()))
        for lid in label_ids or ():
            cleaned_lid = str(lid or "").strip()
            if cleaned_lid:
                params.append(("labelIds", cleaned_lid))
        if page_token and str(page_token).strip():
            params.append(("pageToken", str(page_token).strip()))
        if include_spam_trash:
            params.append(("includeSpamTrash", "true"))

        data = await _gmail_http_request(
            method="GET",
            url=self._user_url("/messages"),
            access_token=access_token,
            operation="list_messages",
            timeout=self._timeout,
            params=params,
            http_client=self._http_client,
        )
        raw_msgs = data.get("messages") or []
        items: list[str] = []
        for entry in raw_msgs:
            if isinstance(entry, Mapping):
                mid = str(entry.get("id") or "").strip()
                if mid:
                    items.append(mid)
            elif isinstance(entry, str) and entry.strip():
                items.append(entry.strip())
        next_token = str(data.get("nextPageToken") or "").strip() or None
        return {
            "items": items,
            "next_page_token": next_token,
            "has_more": bool(next_token),
            "result_size_estimate": int(data.get("resultSizeEstimate") or len(items)),
        }

    async def get_message(
        self,
        *,
        access_token: str,
        message_id: str,
        format: str = "full",
    ) -> dict[str, Any]:
        safe_id = _validate_path_segment(message_id, field_name="message_id")
        fmt = str(format or "full").strip().lower()
        if fmt not in ("full", "metadata", "minimal"):
            fmt = "full"
        data = await _gmail_http_request(
            method="GET",
            url=self._user_url(f"/messages/{quote(safe_id, safe='')}"),
            access_token=access_token,
            operation="get_message",
            timeout=self._timeout,
            params={"format": fmt},
            http_client=self._http_client,
        )
        return normalize_gmail_message(data)


async def get_personal_gmail_token(
    user_id: str,
    *,
    min_remaining_seconds: int = 600,
    force_refresh: bool = False,
    google_client: GoogleOAuthClientProtocol | None = None,
) -> FreshAccessToken:
    """Obtain a fresh personal Gmail read-only OAuth token via the unified OAuth contract."""
    return await ensure_fresh_access_token(
        user_id,
        "google",
        "mail",
        required_scopes=GOOGLE_GMAIL_MIN_SCOPES,
        min_remaining_seconds=min_remaining_seconds,
        force_refresh=force_refresh,
        google_client=google_client,
    )


_default_gmail_personal_mail_client: GmailPersonalMailClientProtocol | None = None


def get_gmail_personal_mail_client() -> GmailPersonalMailClientProtocol:
    global _default_gmail_personal_mail_client
    if _default_gmail_personal_mail_client is None:
        _default_gmail_personal_mail_client = GmailPersonalMailClient()
    return _default_gmail_personal_mail_client


__all__ = [
    "GMAIL_API_V1_BASE",
    "GMAIL_PERSONAL_USER_ID",
    "GmailAPIError",
    "GmailPersonalMailClient",
    "GmailPersonalMailClientProtocol",
    "decode_b64url_bytes",
    "decode_mime_header",
    "extract_body_and_links",
    "extract_http_links",
    "get_gmail_personal_mail_client",
    "get_personal_gmail_token",
    "html_to_plain_text",
    "normalize_gmail_message",
    "parse_feishu_mail_message",
]
