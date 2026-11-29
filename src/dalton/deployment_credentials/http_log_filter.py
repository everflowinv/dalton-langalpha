"""HTTP client logging boundary filter that strips URL queries, fragments, and userinfo.

Prevents presigned archive URLs, redirect grants (e.g. GitHub codeload ``?token=...``),
and query-borne API keys from ever entering ``httpx``, ``httpx2``, ``httpcore``, or
``httpcore2`` logs at ``DEBUG``, ``INFO``, or any higher level.
"""

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

# Match http(s) URLs inside formatted log strings or reprs while stopping before
# whitespace and common repr delimiters (quotes, brackets, parens, commas).
_HTTP_URL_RE = re.compile(r"https?://[^\s\"'<>)\],}]+")

# Match httpcore/httpcore2 debug trace representations of wire target paths and
# Location headers that may carry signed query strings or fragments.
_TARGET_BYTES_SINGLE_RE = re.compile(r"(target=b')([^'?#]*)[?#][^']*(')")
_TARGET_BYTES_DOUBLE_RE = re.compile(r'(target=b")([^"?#]*)[?#][^"]*(")')
_LOCATION_BYTES_SINGLE_RE = re.compile(
    r"(b'location',\s*b')([^'?#]*)[?#][^']*(')", re.IGNORECASE
)
_LOCATION_BYTES_DOUBLE_RE = re.compile(
    r'(b"location",\s*b")([^"?#]*)[?#][^"]*(")', re.IGNORECASE
)

# Python logging attaches filters per logger (not inherited by children), so every
# concrete child logger used by httpcore/httpcore2 must receive the filter too.
HTTP_CLIENT_LOGGER_NAMES: tuple[str, ...] = (
    "httpx",
    "httpx2",
    "httpcore",
    "httpcore.connection",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.proxy",
    "httpcore.socks",
    "httpcore2",
    "httpcore2.connection",
    "httpcore2.http11",
    "httpcore2.http2",
    "httpcore2.proxy",
    "httpcore2.socks",
)


def strip_url_query_fragment_userinfo(url: str) -> str:
    """Return ``url`` with userinfo, query string, and fragment removed."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return url.split("?", 1)[0].split("#", 1)[0]
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def sanitize_http_log_text(text: str) -> str:
    """Strip query strings, fragments, and userinfo from URLs inside a log string."""
    if (
        "?" not in text
        and "#" not in text
        and "@" not in text
    ):
        return text
    cleaned = _HTTP_URL_RE.sub(
        lambda m: strip_url_query_fragment_userinfo(m.group(0)),
        text,
    )
    if "target=b" in cleaned:
        cleaned = _TARGET_BYTES_SINGLE_RE.sub(r"\1\2\3", cleaned)
        cleaned = _TARGET_BYTES_DOUBLE_RE.sub(r"\1\2\3", cleaned)
    if "location" in cleaned.lower():
        cleaned = _LOCATION_BYTES_SINGLE_RE.sub(r"\1\2\3", cleaned)
        cleaned = _LOCATION_BYTES_DOUBLE_RE.sub(r"\1\2\3", cleaned)
    return cleaned


def _sanitize_log_arg(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return sanitize_http_log_text(value)
    if isinstance(value, bytes):
        if b"?" not in value and b"#" not in value and b"@" not in value:
            return value
        return sanitize_http_log_text(value.decode("latin-1")).encode("latin-1")
    # httpx.URL and httpx2.URL objects passed as %s arguments by AsyncClient._send_single_request.
    copy_with = getattr(value, "copy_with", None)
    if callable(copy_with) and hasattr(value, "scheme") and hasattr(value, "query"):
        try:
            return copy_with(userinfo=b"", query=None, fragment=None)
        except Exception:
            return strip_url_query_fragment_userinfo(str(value))
    # httpcore.URL / httpcore2.URL objects carrying raw target bytes.
    target = getattr(value, "target", None)
    if isinstance(target, bytes) and (b"?" in target or b"#" in target):
        return sanitize_http_log_text(str(value))
    return value


class HttpUrlQueryStripLogFilter(logging.Filter):
    """Strip query strings, fragments, and userinfo from outbound HTTP client logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = sanitize_http_log_text(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_sanitize_log_arg(arg) for arg in record.args)
        elif isinstance(record.args, dict):
            record.args = {
                k: _sanitize_log_arg(v) for k, v in record.args.items()
            }
        elif record.args is not None:
            record.args = _sanitize_log_arg(record.args)
        return True


_HTTP_URL_QUERY_STRIP_FILTER = HttpUrlQueryStripLogFilter()


def install_http_log_sanitizers() -> None:
    """Attach the URL query/fragment-stripping filter to HTTP client loggers (idempotent)."""
    for name in HTTP_CLIENT_LOGGER_NAMES:
        target_logger = logging.getLogger(name)
        if _HTTP_URL_QUERY_STRIP_FILTER not in target_logger.filters:
            target_logger.addFilter(_HTTP_URL_QUERY_STRIP_FILTER)


__all__ = [
    "HTTP_CLIENT_LOGGER_NAMES",
    "HttpUrlQueryStripLogFilter",
    "install_http_log_sanitizers",
    "sanitize_http_log_text",
    "strip_url_query_fragment_userinfo",
]
