"""Single source of truth for Dalton local-budget constants.

Stdlib-only sibling of ``src.dalton.profile`` / ``src.dalton.sec_identity`` so
the budget gate, ledger and standalone verification scripts
(``scripts/dalton/realrun/g1_budget.py``) read the exact same values without
duplicating literals or importing heavy app dependencies.
"""

from __future__ import annotations

BUDGET_RESERVE_CHUNK_USD: float = 1.00
BUDGET_ADMISSION_FLOOR_USD: float = 0.25
BUDGET_LEASE_TTL_SECONDS: int = 300
