"""Unified SEC EDGAR identity resolution shared by Dalton settings and EDGAR tools.

Keep this module stdlib-only at import time so ``src/tools/sec/edgar.py`` and
standalone scripts can import it without triggering ``src.dalton.settings`` or
``src.config``.
"""

from __future__ import annotations

import logging
import os

DEFAULT_SEC_USER_AGENT = "DaltonResearch sec-contact@example.com"
SEC_IDENTITY_ENV_KEYS: tuple[str, ...] = (
    "SEC_USER_AGENT",
    "EDGAR_IDENTITY",
    "DALTON_SEC_USER_AGENT",
    "DALTON_DATA_TASK_SEC_USER_AGENT",
)

_warned_placeholder = False


def resolve_sec_user_agent() -> tuple[str, bool]:
    """Return ``(identity, is_configured)`` from startup env snapshot + saved snapshot.

    Precedence (§2.4 ①):
    ``SEC_USER_AGENT`` > ``EDGAR_IDENTITY`` > ``DALTON_SEC_USER_AGENT`` >
    ``DALTON_DATA_TASK_SEC_USER_AGENT`` > ``DEFAULT_SEC_USER_AGENT``.

    In backend workers after ``setup_settings`` has taken its startup snapshot,
    evaluates strictly from frozen ``_at_start`` and committed ``_active_snapshot``
    so web updates and clears take effect immediately without stale ``os.environ``
    sticking. Standalone subprocesses and pre-boot callers fall back to ``os.environ``.
    """
    try:
        from src.server.services.setup_settings import environment as setup_env

        at_start = setup_env._at_start
    except Exception:
        at_start = None

    if at_start is not None:
        for key in SEC_IDENTITY_ENV_KEYS:
            raw = at_start.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip(), True
        try:
            from src.dalton.deployment_credentials import catalog as dc_catalog
            from src.dalton.deployment_credentials.snapshot import get_active_snapshot

            if dc_catalog.DEFAULT_MAX_BATCH >= 2:
                saved = get_active_snapshot().values.get("SEC_USER_AGENT")
                if isinstance(saved, str) and saved.strip():
                    return saved.strip(), True
        except Exception:
            pass
        return DEFAULT_SEC_USER_AGENT, False

    for key in SEC_IDENTITY_ENV_KEYS:
        value = os.getenv(key, "").strip()
        if value:
            return value, True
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
