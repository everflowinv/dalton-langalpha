"""Unified SEC EDGAR identity resolution shared by Dalton settings and EDGAR tools.

Keep this module stdlib-only at import time so ``src/tools/sec/edgar.py`` and
standalone scripts can import it without triggering ``src.dalton.settings`` or
``src.config``.
"""

from __future__ import annotations

import logging
import os
import re

DEFAULT_SEC_USER_AGENT = "DaltonResearch sec-contact@example.com"
SEC_IDENTITY_ENV_KEYS: tuple[str, ...] = (
    "SEC_USER_AGENT",
    "EDGAR_IDENTITY",
    "DALTON_SEC_USER_AGENT",
    "DALTON_DATA_TASK_SEC_USER_AGENT",
)

_MAX_SEC_USER_AGENT_LENGTH = 4096
_EMAIL_TOKEN_RE = re.compile(r"[^\s@<>()]+@[^\s@<>()]+\.[^\s@<>()]+")

_warned_placeholder = False


def _is_unexpanded_placeholder(stripped: str) -> bool:
    """Whether a trimmed string is a literal unexpanded ``${...}`` env placeholder."""
    return stripped.startswith("${") and stripped.endswith("}")


def validate_sec_user_agent_header(raw: str | None) -> tuple[str | None, str | None]:
    """Validate HTTP ``User-Agent`` header safety shared by save and runtime.

    Checks the raw input BEFORE trimming plain ASCII spaces (``' '``) so
    leading/trailing CR, LF, TAB, other control characters, or non-ASCII
    whitespace (e.g. NBSP ``\\u00a0``) are rejected rather than silently stripped,
    and control-character-only strings are never treated as blank.

    Returns ``(cleaned_or_none, error_reason_or_none)``:
    - Missing, plain-space blank, or unexpanded ``${...}`` placeholder -> ``(None, None)``
    - Any ASCII control character (``< 0x20`` or ``0x7F``, including CR/LF/NUL/TAB)
      -> ``(None, "non_printable")``
    - Any non-ASCII character (``> 0x7E``, which fails HTTP header latin-1/ASCII encoding)
      -> ``(None, "non_ascii_header")``
    - Exceeds 4096 chars -> ``(None, "value_too_long")``
    """
    if not isinstance(raw, str):
        return None, None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return None, "non_printable"
    if any(ord(ch) > 0x7E for ch in raw):
        return None, "non_ascii_header"
    stripped = raw.strip(" ")
    if not stripped or _is_unexpanded_placeholder(stripped):
        return None, None
    if len(stripped) > _MAX_SEC_USER_AGENT_LENGTH:
        return None, "value_too_long"
    return stripped, None


def validate_sec_user_agent_value(raw: str | None) -> tuple[str | None, str | None]:
    """Validate a saved ``SEC_USER_AGENT`` value (HTTP header safety + EDGAR usability + org & email)."""
    cleaned, header_err = validate_sec_user_agent_header(raw)
    if header_err is not None:
        return None, header_err
    if cleaned is None:
        if isinstance(raw, str) and _is_unexpanded_placeholder(raw.strip(" ")):
            return None, "invalid_sec_user_agent"
        return None, None
    from src.data_client.edgar_access import usable_edgar_identity

    usable = usable_edgar_identity(cleaned)
    if usable is None:
        return None, "invalid_sec_user_agent"
    email_match = _EMAIL_TOKEN_RE.search(usable)
    remainder = (
        usable[: email_match.start()] + " " + usable[email_match.end() :]
        if email_match
        else ""
    ).strip()
    if email_match is None or not remainder:
        return None, "invalid_sec_user_agent"
    return usable, None


def resolve_sec_user_agent() -> tuple[str, bool]:
    """Return ``(identity, is_configured)`` from the authoritative credential group or env.

    Precedence (§2.4 ①):
    ``SEC_USER_AGENT`` > ``EDGAR_IDENTITY`` > ``DALTON_SEC_USER_AGENT`` >
    ``DALTON_DATA_TASK_SEC_USER_AGENT`` > ``DEFAULT_SEC_USER_AGENT``.

    In Dalton backend workers after ``setup_settings`` has taken its startup snapshot,
    resolves strictly via ``get_credential_group("sec_identity")`` so header validation,
    env locks, and web updates/clears share one single source of truth. Non-Dalton
    deployments, pre-boot callers, and standalone subprocesses fall back to ``os.environ``
    using the same ``validate_sec_user_agent_header`` check.
    """
    dalton_active = False
    try:
        from src.dalton.settings import is_dalton_enabled
        from src.server.services.setup_settings import environment as setup_env

        dalton_active = bool(is_dalton_enabled()) and setup_env._at_start is not None
    except Exception:
        dalton_active = False

    if dalton_active:
        try:
            from src.dalton.deployment_credentials.snapshot import get_credential_group

            res = get_credential_group("sec_identity")
            if res.ready:
                val = res.values.get("SEC_USER_AGENT", "")
                if val:
                    return val, True
            return DEFAULT_SEC_USER_AGENT, False
        except Exception:
            return DEFAULT_SEC_USER_AGENT, False

    for key in SEC_IDENTITY_ENV_KEYS:
        cleaned, header_err = validate_sec_user_agent_header(os.getenv(key))
        if header_err is not None:
            return DEFAULT_SEC_USER_AGENT, False
        if cleaned is not None:
            return cleaned, True
    return DEFAULT_SEC_USER_AGENT, False


def ensure_edgar_identity_env(log: logging.Logger | None = None) -> str:
    """Synchronize ``os.environ['EDGAR_IDENTITY']`` with ``resolve_sec_user_agent()``.

    Called lazily before in-process EDGAR reads (never at module import time) so
    updates and clears propagate immediately without polluting startup snapshots.
    """
    global _warned_placeholder
    identity, configured = resolve_sec_user_agent()
    if not configured and log is not None and not _warned_placeholder:
        _warned_placeholder = True
        log.warning(
            "Neither SEC_USER_AGENT nor EDGAR_IDENTITY is set: SEC asks every client to "
            "name itself with an organization/name and email (\"<Organization> <contact_email>\"). "
            "Using neutral placeholder %r.",
            identity,
        )
    if os.environ.get("EDGAR_IDENTITY") != identity:
        os.environ["EDGAR_IDENTITY"] = identity
    return identity
