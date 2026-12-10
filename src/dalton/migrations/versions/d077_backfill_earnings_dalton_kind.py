"""Dalton d077: fill ``metadata.dalton_kind`` on earnings tasks that predate it.

Earnings tasks are created with ``dalton_kind`` = ``earnings_tm3`` / ``earnings_t0`` /
``earnings_tp1`` (``infer_dalton_kind_from_name`` in ``src.dalton.autonomy.schedule``).
Older rows named ``dalton-<t>-earn-<period>-<tm3|t0|tp1>`` have no ``dalton_kind``; this
fills it once from the name, so preflight reads the declared kind instead of guessing
from the name. Rows that already carry a ``dalton_kind`` are left as they are.

Each filled row is also marked ``dalton_kind_backfilled = true``. Downgrade removes both
keys from marked rows only, so a backend rolled back to d076 infers the kind from the name
again; rows that declared a kind before this migration are untouched.

Revision ID: d077
Revises: d076
Create Date: 2026-12-10
"""

from typing import Sequence, Union

from alembic import op

revision: str = "d077"
down_revision: Union[str, None] = "d076"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Same shape as ``_SCHEDULE_EARN_RE`` in ``src.dalton.autonomy.schedule``.
EARN_NAME_PATTERN = r"^dalton-[a-z0-9][a-z0-9._-]{0,19}-earn-[a-z0-9._-]+-(t0|tp1|tm3)$"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        f"""
        UPDATE automations
           SET metadata = COALESCE(metadata, '{{}}'::jsonb)
                 || jsonb_build_object(
                      'dalton_kind',
                      'earnings_' || substring(LOWER(BTRIM(name)) FROM '{EARN_NAME_PATTERN}'),
                      'dalton_kind_backfilled',
                      true
                    )
         WHERE LOWER(BTRIM(name)) ~ '{EARN_NAME_PATTERN}'
           AND (metadata IS NULL OR jsonb_typeof(metadata) = 'object')
           AND COALESCE(BTRIM(metadata->>'dalton_kind'), '') = ''
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        UPDATE automations
           SET metadata = metadata - 'dalton_kind' - 'dalton_kind_backfilled'
         WHERE jsonb_typeof(metadata) = 'object'
           AND metadata->>'dalton_kind_backfilled' = 'true'
        """
    )
