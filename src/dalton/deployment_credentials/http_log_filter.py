"""HTTP client logging boundary filter that strips URL queries, fragments, and userinfo.

Prevents presigned archive URLs, redirect grants (e.g. GitHub codeload ``?token=...``),
and query-borne API keys from ever entering ``httpx``, ``httpx2``, ``httpcore``, or
``httpcore2`` logs at ``DEBUG``, ``INFO``, or any higher level.
"""

from __future__ import annotations

import ast
import logging
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

# Match http(s) URLs inside formatted log strings or reprs. Commas are allowed
# inside query/fragment segments so unencoded commas in signed query strings
# cannot truncate stripping; outside query/fragment, stop at common repr
# delimiters (quotes, brackets, parens, commas).
_HTTP_URL_RE = re.compile(r"https?://[^\s\"'<>)\],}]+(?:[?#][^\s\"'<>)\]}]+)?")

# Match httpcore/httpcore2 debug trace representations of Location response
# headers and wire target paths using full Python bytes-literal grammar so
# unencoded commas or delimiters inside the value are stripped as a whole
# before any generic URL regex runs.
_LOCATION_HEADER_BYTES_SINGLE_RE = re.compile(
    r"(\(\s*b['\"]location['\"]\s*,\s*)(b'(?:\\.|[^'\\])*')(\s*\))",
    re.IGNORECASE,
)
_LOCATION_HEADER_BYTES_DOUBLE_RE = re.compile(
    r'(\(\s*b[\'"]location[\'"]\s*,\s*)(b"(?:\\.|[^"\\])*")(\s*\))',
    re.IGNORECASE,
)
_TARGET_BYTES_SINGLE_RE = re.compile(r"(target=)(b'(?:\\.|[^'\\])*')")
_TARGET_BYTES_DOUBLE_RE = re.compile(r'(target=)(b"(?:\\.|[^"\\])*")')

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
        base = url.split("?", 1)[0].split("#", 1)[0]
        if "://" in base:
            scheme, rest = base.split("://", 1)
            authority, sep, path = rest.partition("/")
            if "@" in authority:
                authority = authority.rsplit("@", 1)[1]
            return f"{scheme}://{authority}{sep}{path}"
        return base
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = f"{host}:{port}" if port is not None else host
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _sanitize_bytes_url_literal(literal: str) -> str:
    """Strip query/fragment/userinfo from a Python bytes literal representing a URL or target."""
    try:
        raw = ast.literal_eval(literal)
    except (SyntaxError, ValueError):
        return "b'<redacted>'"
    if not isinstance(raw, bytes):
        return "b'<redacted>'"
    decoded = raw.decode("latin-1")
    if "?" not in decoded and "#" not in decoded and "@" not in decoded:
        return literal
    cleaned = strip_url_query_fragment_userinfo(decoded)
    return repr(cleaned.encode("latin-1"))


def _strip_location_value(value: Any) -> Any:
    if isinstance(value, bytes):
        decoded = value.decode("latin-1")
        if "?" not in decoded and "#" not in decoded and "@" not in decoded:
            return value
        return strip_url_query_fragment_userinfo(decoded).encode("latin-1")
    if isinstance(value, str):
        if "?" not in value and "#" not in value and "@" not in value:
            return value
        return strip_url_query_fragment_userinfo(value)
    return value


def sanitize_http_log_text(text: str) -> str:
    """Strip query strings, fragments, and userinfo from URLs inside a log string."""
    if "?" not in text and "#" not in text and "@" not in text:
        return text
    cleaned = text
    # Strip full Location header values and wire target paths FIRST so the
    # generic URL regex cannot truncate before an unencoded comma inside them.
    if "location" in cleaned.lower():
        cleaned = _LOCATION_HEADER_BYTES_SINGLE_RE.sub(
            lambda m: f"{m.group(1)}{_sanitize_bytes_url_literal(m.group(2))}{m.group(3)}",
            cleaned,
        )
        cleaned = _LOCATION_HEADER_BYTES_DOUBLE_RE.sub(
            lambda m: f"{m.group(1)}{_sanitize_bytes_url_literal(m.group(2))}{m.group(3)}",
            cleaned,
        )
    if "target=b" in cleaned:
        cleaned = _TARGET_BYTES_SINGLE_RE.sub(
            lambda m: f"{m.group(1)}{_sanitize_bytes_url_literal(m.group(2))}",
            cleaned,
        )
        cleaned = _TARGET_BYTES_DOUBLE_RE.sub(
            lambda m: f"{m.group(1)}{_sanitize_bytes_url_literal(m.group(2))}",
            cleaned,
        )
    cleaned = _HTTP_URL_RE.sub(
        lambda m: strip_url_query_fragment_userinfo(m.group(0)),
        cleaned,
    )
    return cleaned


def _sanitize_log_arg(value: Any, _depth: int = 0) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return sanitize_http_log_text(value)
    if isinstance(value, bytes):
        if b"?" not in value and b"#" not in value and b"@" not in value:
            return value
        return sanitize_http_log_text(value.decode("latin-1")).encode("latin-1")
    if _depth < 4:
        if isinstance(value, tuple):
            if len(value) == 2 and (
                (isinstance(value[0], bytes) and value[0].lower() == b"location")
                or (isinstance(value[0], str) and value[0].lower() == "location")
            ):
                return (value[0], _strip_location_value(value[1]))
            return tuple(_sanitize_log_arg(item, _depth + 1) for item in value)
        if isinstance(value, list):
            return [_sanitize_log_arg(item, _depth + 1) for item in value]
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
