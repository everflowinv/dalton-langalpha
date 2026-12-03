"""Standalone external-readability policy primitives and short-TTL cache for ``dalton-research-host``.

Kept free of top-level backend/server imports so ``src/dalton/research_host`` stays
importable in isolated staging checkouts and ``--self-test`` probes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

logger = logging.getLogger("dalton-research-host")

RESEARCH_SOURCE_EXTERNAL_READABLE_KEY: str = "DALTON_RESEARCH_SOURCE_EXTERNAL_READABLE"
DEFAULT_EXTERNAL_ACCESS_CACHE_TTL_S: float = 10.0
MIN_EXTERNAL_ACCESS_CACHE_TTL_S: float = 0.0
MAX_EXTERNAL_ACCESS_CACHE_TTL_S: float = 300.0

_SOURCE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_EXCLUDED_META_ROUTES: frozenset[str] = frozenset({"federated"})


def normalize_source_id(value: Any) -> str:
    return str(value or "").strip().lower()


def validate_source_id(value: Any) -> str | None:
    """Return normalized source_id if valid and configurable, else ``None``."""
    norm = normalize_source_id(value)
    if not norm or norm in _EXCLUDED_META_ROUTES:
        return None
    if not _SOURCE_ID_RE.fullmatch(norm):
        return None
    return norm


def parse_overrides_json(raw: str | None) -> dict[str, bool]:
    """Parse ``DALTON_RESEARCH_SOURCE_EXTERNAL_READABLE`` JSON safely."""
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        logger.warning("Ignoring malformed %s JSON payload", RESEARCH_SOURCE_EXTERNAL_READABLE_KEY)
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: dict[str, bool] = {}
    for k, v in parsed.items():
        sid = validate_source_id(k)
        if sid is not None and isinstance(v, bool):
            out[sid] = v
    return out


def serialize_overrides_json(overrides: Mapping[str, bool]) -> str:
    cleaned = {
        sid: bool(v)
        for k, v in sorted(overrides.items())
        if (sid := validate_source_id(k)) is not None and isinstance(v, bool)
    }
    return json.dumps(cleaned, sort_keys=True, separators=(",", ":"))


def resolve_source_external_readable(
    source_id: str,
    *,
    default: bool,
    overrides: Mapping[str, bool] | None = None,
) -> bool:
    """Compute effective external readability: admin override wins, else connector default."""
    norm = normalize_source_id(source_id)
    if overrides and norm in overrides:
        val = overrides[norm]
        if isinstance(val, bool):
            return val
    return default is True


def resolve_cache_ttl_s(environ: Mapping[str, str] | None = None) -> float:
    env = os.environ if environ is None else environ
    raw = str(env.get("DALTON_RESEARCH_EXTERNAL_ACCESS_CACHE_TTL_S") or "").strip()
    if not raw:
        return DEFAULT_EXTERNAL_ACCESS_CACHE_TTL_S
    try:
        parsed = float(raw)
    except ValueError:
        return DEFAULT_EXTERNAL_ACCESS_CACHE_TTL_S
    return max(MIN_EXTERNAL_ACCESS_CACHE_TTL_S, min(MAX_EXTERNAL_ACCESS_CACHE_TTL_S, parsed))


async def _default_db_overrides_loader() -> dict[str, bool]:
    """Lazily load overrides from Postgres ``deployment_settings``.

    Propagates connection, query, and decryption errors so callers can
    distinguish a read failure from a clean empty override set.
    """
    from src.dalton.research_source_access import _load_overrides_from_db

    return await _load_overrides_from_db()


class ExternalAccessPolicyCache:
    """Short-TTL async cache for admin external-readability overrides.

    Distinguishes three states:
    - Never successfully loaded (``has_loaded is False``): ``get_overrides_or_none()``
      returns ``None`` so external callers fail closed (unreadable).
    - Loaded with empty overrides (``{}``): connector defaults apply.
    - Reload failure after a prior successful load/push: retains the last
      known-good overrides instead of clearing them.
    """

    def __init__(
        self,
        *,
        ttl_s: float = DEFAULT_EXTERNAL_ACCESS_CACHE_TTL_S,
        loader: Callable[[], Awaitable[Mapping[str, bool]]] | None = None,
        clock: Callable[[], float] = time.monotonic,
        load_timeout_s: float = 1.5,
    ) -> None:
        self.ttl_s = max(0.0, float(ttl_s))
        self._loader = loader
        self._clock = clock
        self._load_timeout_s = max(0.05, float(load_timeout_s))
        self._overrides: dict[str, bool] = {}
        self._has_loaded: bool = False
        self._loaded_at: float | None = None
        self._lock = asyncio.Lock()

    @property
    def has_loaded(self) -> bool:
        return self._has_loaded

    def get_cached_overrides(self) -> dict[str, bool]:
        return dict(self._overrides)

    def update_overrides(self, overrides: Mapping[str, bool]) -> None:
        cleaned = {
            sid: bool(v)
            for k, v in overrides.items()
            if (sid := validate_source_id(k)) is not None and isinstance(v, bool)
        }
        self._overrides = cleaned
        self._has_loaded = True
        self._loaded_at = self._clock()

    def invalidate(self) -> None:
        self._loaded_at = None

    async def get_overrides_or_none(self, *, force_refresh: bool = False) -> dict[str, bool] | None:
        """Return effective overrides, or ``None`` if no load/push has ever succeeded."""
        now = self._clock()
        if (
            not force_refresh
            and self._has_loaded
            and self._loaded_at is not None
            and (now - self._loaded_at) < self.ttl_s
        ):
            return dict(self._overrides)

        async with self._lock:
            now = self._clock()
            if (
                not force_refresh
                and self._has_loaded
                and self._loaded_at is not None
                and (now - self._loaded_at) < self.ttl_s
            ):
                return dict(self._overrides)
            loader = self._loader or _default_db_overrides_loader
            try:
                loaded = await asyncio.wait_for(loader(), timeout=self._load_timeout_s)
                if not isinstance(loaded, Mapping):
                    raise TypeError(
                        f"External access policy loader returned {type(loaded).__name__}, expected Mapping"
                    )
                cleaned = {
                    sid: bool(v)
                    for k, v in loaded.items()
                    if (sid := validate_source_id(k)) is not None and isinstance(v, bool)
                }
                self._overrides = cleaned
                self._has_loaded = True
                self._loaded_at = self._clock()
                return dict(self._overrides)
            except Exception as exc:
                if self._has_loaded:
                    logger.warning(
                        "External access policy reload failed (%s); retaining last known-good overrides",
                        type(exc).__name__,
                    )
                    return dict(self._overrides)
                logger.warning(
                    "External access policy initial load failed (%s); failing closed for external callers",
                    type(exc).__name__,
                )
                return None

    async def get_overrides(self, *, force_refresh: bool = False) -> dict[str, bool]:
        loaded = await self.get_overrides_or_none(force_refresh=force_refresh)
        return {} if loaded is None else loaded
