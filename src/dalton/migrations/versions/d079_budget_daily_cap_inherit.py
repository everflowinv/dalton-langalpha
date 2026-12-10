"""Dalton d079: an empty ``dalton_budget_config.daily_cap_usd`` follows the team default.

A member who saves only other budget fields (single-task cap, cash fallback cap)
keeps ``daily_cap_usd`` empty, and the budget reads the team's new-member default
daily cap (saved on the budget page, else ``dalton.yaml``) at each check, so a later
change of the team default reaches them. The ``>= 0`` check still applies to saved
values. Existing rows keep their values.

Downgrade fills empty values with the team default in effect at that moment, then
restores ``NOT NULL``.

Revision ID: d079
Revises: d078
Create Date: 2026-12-10
"""

from decimal import Decimal, InvalidOperation
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "d079"
down_revision: Union[str, None] = "d078"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE dalton_budget_config ALTER COLUMN daily_cap_usd DROP NOT NULL")


def _team_default_daily_cap(conn) -> Decimal:
    """Same order as ``resolve_user_budget_config``: saved team value, then dalton.yaml, else 0."""
    from src.config.encryption import encryption_configured, get_encryption_key
    from src.dalton.budget.team_defaults import NEW_MEMBER_DAILY_CAP_SETTING_KEY
    from src.dalton.settings import get_dalton_settings

    has_saved = (
        conn.execute(
            sa.text("SELECT 1 FROM deployment_settings WHERE name = :name"),
            {"name": NEW_MEMBER_DAILY_CAP_SETTING_KEY},
        ).first()
        is not None
    )
    if has_saved:
        if not encryption_configured():
            return Decimal("0")
        try:
            with conn.begin_nested():
                raw = conn.execute(
                    sa.text(
                        "SELECT pgp_sym_decrypt(value, :key) FROM deployment_settings "
                        "WHERE name = :name"
                    ),
                    {"key": get_encryption_key(), "name": NEW_MEMBER_DAILY_CAP_SETTING_KEY},
                ).scalar()
            value = Decimal(str(raw).strip())
        except (sa.exc.DBAPIError, InvalidOperation):
            return Decimal("0")
        return value if value.is_finite() and value >= 0 else Decimal("0")
    yaml_default = get_dalton_settings().budget.default_daily_cap_usd
    return Decimal(str(yaml_default)) if yaml_default is not None else Decimal("0")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    conn = op.get_bind()
    conn.execute(
        sa.text(
            "UPDATE dalton_budget_config SET daily_cap_usd = :cap WHERE daily_cap_usd IS NULL"
        ),
        {"cap": _team_default_daily_cap(conn)},
    )
    op.execute("ALTER TABLE dalton_budget_config ALTER COLUMN daily_cap_usd SET NOT NULL")
