"""Retired one-time legacy overlay import entrypoints.

The one-time import into PostgreSQL ``dalton_team_model_catalog`` has completed
(``legacy_sync_import_status = 'imported'``). These entrypoints remain solely so
the upstream startup hook (``src/server/app/lifespan.py``) and admin resolve
route report completion cleanly without reading local overlay files.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from src.dalton.services.team_model_catalog.constants import CatalogConflictError


async def run_startup_legacy_sync_import(
    *,
    legacy_path: Path | None = None,
) -> dict[str, Any]:
    """No-op startup hook reporting that the one-time import is already complete."""
    del legacy_path
    return {
        "status": "imported",
        "revision": None,
        "archived_to": None,
    }


async def resolve_legacy_import(
    *,
    actor_user_id: str,
    action: str,
    persist_known_retired: bool = True,
    expected_revision: int | None = None,
    comment: str | None = None,
    legacy_path: Path | None = None,
) -> dict[str, Any]:
    """Report that the one-time legacy import is already complete."""
    del actor_user_id, action, persist_known_retired, expected_revision, comment, legacy_path
    raise CatalogConflictError(
        "legacy_import_not_failed",
        "Legacy import status is 'imported'; one-time import is already complete.",
        extra={"legacy_sync_import_status": "imported"},
    )
