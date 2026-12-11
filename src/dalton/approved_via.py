"""Where a company task write was approved: one definition for the request model and Dalton code."""

from __future__ import annotations

from typing import Literal, get_args

ApprovedVia = Literal["web", "channel_button"]
ALLOWED_APPROVED_VIA: frozenset[str] = frozenset(get_args(ApprovedVia))
