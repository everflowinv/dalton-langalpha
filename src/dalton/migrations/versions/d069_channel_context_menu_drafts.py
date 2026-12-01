"""Dalton d069: Discord message context menu draft tokens table.

Creates ``dalton_channel_context_menu_drafts`` (15-minute single-use Modal
submission tokens) plus partial expiry index ``idx_dalton_channel_ctx_drafts_expires``.
Consumption atomically writes into existing ``dalton_channel_inbound_events``
(zero schema change on inbound ledger).

Note: ``down_revision`` points to ``"d067"`` on this branch; integration merge
re-parents it onto ``"d068"``.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "d069"
down_revision: str | None = "d067"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS dalton_channel_context_menu_drafts (
            draft_nonce_hash VARCHAR(64) PRIMARY KEY,
            platform VARCHAR(32) NOT NULL DEFAULT 'discord' CHECK (platform = 'discord'),
            dalton_user_id VARCHAR(255) NOT NULL,
            clicker_platform_user_id VARCHAR(255) NOT NULL,
            source_chat_type VARCHAR(16) NOT NULL CHECK (source_chat_type IN ('dm', 'group')),
            source_chat_address VARCHAR(255) NOT NULL,
            source_guild_id VARCHAR(255) NULL,
            source_channel_id VARCHAR(255) NOT NULL,
            source_channel_type INTEGER NULL,
            source_parent_channel_id VARCHAR(255) NULL,
            target_message_id VARCHAR(255) NOT NULL,
            allow_public_thread BOOLEAN NOT NULL DEFAULT FALSE,
            expires_at TIMESTAMPTZ NOT NULL,
            consumed_at TIMESTAMPTZ NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_dalton_channel_ctx_drafts_expires
            ON dalton_channel_context_menu_drafts (expires_at)
            WHERE consumed_at IS NULL
        """
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("DROP INDEX IF EXISTS idx_dalton_channel_ctx_drafts_expires")
    op.execute("DROP TABLE IF EXISTS dalton_channel_context_menu_drafts")
