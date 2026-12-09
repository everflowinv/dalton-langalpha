"""Report profiles the app offers (``GET /api/v1/dalton/report-profiles``).

Read from the exposed skills' own declarations (``src.dalton.report_skills``), so
a skill that is disabled or not in this release package is absent.
"""

from __future__ import annotations

from fastapi import APIRouter

from src.dalton.report_skills import report_profile_catalog
from src.server.utils.api import CurrentUserId

router = APIRouter(prefix="/api/v1/dalton/report-profiles", tags=["Dalton Report Profiles"])


@router.get("")
async def list_report_profiles(user_id: CurrentUserId) -> dict[str, list[dict[str, object]]]:
    del user_id  # login required; the list is the same for every user
    return report_profile_catalog()
