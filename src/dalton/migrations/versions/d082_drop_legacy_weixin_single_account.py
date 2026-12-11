"""Dalton d082: irreversibly drop legacy single-account WeChat tables, rows, columns, and raw_payload secrets.

Online database logical cleanup (design doc §2.3 item 3) in a single transaction:
1. Sets ``SET LOCAL lock_timeout = '5s'`` before both DML and DDL.
2. Scrubs legacy WeChat secret keys from ``dalton_channel_inbound_events.raw_payload``
   (top-level keys, ``attachments[]`` item keys, and ``raw`` / ``raw.attachments[]``
   nested keys) while skipping in-flight rows whose ``encrypted_weixin_media_meta IS NULL``
   so pending attachments remain recoverable.
3. Drops ``dalton_channel_weixin_state`` and ``dalton_channel_weixin_context_tokens``,
   deletes ``platform = 'weixin'`` rows from ``dalton_channel_identities`` and
   ``dalton_channel_bind_codes``, and drops the 7 legacy ``weixin_context_*`` columns
   from ``dalton_channel_identities``.

Note on scope & rollback:
- This migration performs online DB logical cleanup only; pre-deploy backups and WAL still
  retain historical values.
- ``downgrade()`` raises ``RuntimeError`` unconditionally; rolling back past ``d082``
  requires restoring from the verified pre-deploy restore point.

Revision ID: d082
Revises: d081
Create Date: 2026-12-11
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "d082"
down_revision: str | None = "d081"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# ---------------------------------------------------------------------------
# Single source of truth for dropped objects, raw_payload keys, and in-flight
# guard — consumed by both d082.upgrade() and prod pre/post-deploy SQL checks.
# ---------------------------------------------------------------------------

LEGACY_DROP_TABLES: tuple[str, ...] = (
    "dalton_channel_weixin_state",
    "dalton_channel_weixin_context_tokens",
)

LEGACY_IDENTITY_DROP_COLUMNS: tuple[str, ...] = (
    "weixin_context_token",
    "encrypted_weixin_context_token",
    "weixin_context_bot_id",
    "weixin_context_bot_generation",
    "weixin_context_seq",
    "weixin_context_seq_source",
    "weixin_context_updated_at",
)

RAW_PAYLOAD_TOP_LEVEL_DROP_KEYS: tuple[str, ...] = (
    "weixin_attachments",
    "weixin_context_token",
    "context_token",
)

RAW_PAYLOAD_MEDIA_DROP_KEYS: tuple[str, ...] = (
    "aesKeyBase64",
    "aesKeyHex",
    "encryptQueryParam",
    "fullUrl",
)

RAW_PAYLOAD_RAW_SUBOBJECT_DROP_KEYS: tuple[str, ...] = (
    *RAW_PAYLOAD_TOP_LEVEL_DROP_KEYS,
    *RAW_PAYLOAD_MEDIA_DROP_KEYS,
)

# Non-terminal inbound states aligned with idx_dalton_channel_inbound_events_recovery (d031)
# and channel_gateway.py startup recovery (including hitl_claimed).
INFLIGHT_INBOUND_STATUSES: tuple[str, ...] = (
    "pending",
    "received",
    "accepted",
    "dispatched",
    "streaming",
    "steered",
    "pending_resubmit",
    "hitl_claimed",
)

DOWNGRADE_ERROR_MESSAGE = (
    "Legacy single-account WeChat tables and rows were permanently removed; "
    "downgrading past this revision is unsupported."
)


def sql_text_array(values: Sequence[str]) -> str:
    quoted = ", ".join("'" + v.replace("'", "''") + "'" for v in values)
    return f"ARRAY[{quoted}]"


def _sql_text_list(values: Sequence[str]) -> str:
    return ", ".join("'" + v.replace("'", "''") + "'" for v in values)


def build_inflight_unencrypted_media_predicate(alias: str = "") -> str:
    """Return a strictly 2-valued SQL boolean for in-flight rows with NULL encrypted_weixin_media_meta.

    Uses COALESCE / IS NOT DISTINCT FROM so NULL columns (notably command_effect_status)
    never turn ``NOT (<predicate>)`` into SQL UNKNOWN and accidentally skip terminal rows.
    """
    p = f"{alias}." if alias else ""
    statuses = _sql_text_list(INFLIGHT_INBOUND_STATUSES)
    return (
        "(\n"
        "    (\n"
        f"        COALESCE({p}status IN ({statuses}), FALSE)\n"
        f"        OR COALESCE({p}fallback_pending, FALSE)\n"
        f"        OR COALESCE({p}command_reply_pending, FALSE)\n"
        f"        OR ({p}command_effect_status IS NOT DISTINCT FROM 'pending_cancel')\n"
        "    )\n"
        f"    AND {p}encrypted_weixin_media_meta IS NULL\n"
        ")"
    )


def build_raw_payload_path_predicates(alias: str = "") -> dict[str, str]:
    """Return per-path SQL predicates matching legacy WeChat secret keys in ``raw_payload``."""
    p = f"{alias}." if alias else ""
    top_arr = sql_text_array(RAW_PAYLOAD_TOP_LEVEL_DROP_KEYS)
    media_arr = sql_text_array(RAW_PAYLOAD_MEDIA_DROP_KEYS)
    raw_arr = sql_text_array(RAW_PAYLOAD_RAW_SUBOBJECT_DROP_KEYS)

    top_level = f"({p}raw_payload ?| {top_arr})"
    attachments = (
        f"(jsonb_typeof({p}raw_payload->'attachments') = 'array' "
        f"AND EXISTS ("
        f"SELECT 1 FROM jsonb_array_elements({p}raw_payload->'attachments') AS elem "
        f"WHERE jsonb_typeof(elem) = 'object' AND elem ?| {media_arr}"
        f"))"
    )
    raw_direct = (
        f"(jsonb_typeof({p}raw_payload->'raw') = 'object' "
        f"AND ({p}raw_payload->'raw') ?| {raw_arr})"
    )
    raw_attachments = (
        f"(jsonb_typeof({p}raw_payload->'raw') = 'object' "
        f"AND jsonb_typeof({p}raw_payload->'raw'->'attachments') = 'array' "
        f"AND EXISTS ("
        f"SELECT 1 FROM jsonb_array_elements({p}raw_payload->'raw'->'attachments') AS elem "
        f"WHERE jsonb_typeof(elem) = 'object' AND elem ?| {media_arr}"
        f"))"
    )
    return {
        "top_level": top_level,
        "attachments": attachments,
        "raw_direct": raw_direct,
        "raw_attachments": raw_attachments,
    }


def build_raw_payload_has_any_secret_predicate(alias: str = "") -> str:
    """Return SQL predicate matching any legacy secret path in ``raw_payload``."""
    preds = build_raw_payload_path_predicates(alias)
    return "(\n    " + "\n    OR ".join(preds.values()) + "\n)"


def _scrub_attachments_array_sql(array_expr: str) -> str:
    media_arr = sql_text_array(RAW_PAYLOAD_MEDIA_DROP_KEYS)
    return (
        "(\n"
        "    SELECT COALESCE(\n"
        "        jsonb_agg(\n"
        "            CASE\n"
        "                WHEN jsonb_typeof(elem) = 'object'\n"
        f"                THEN elem - {media_arr}\n"
        "                ELSE elem\n"
        "            END\n"
        "            ORDER BY ord\n"
        "        ),\n"
        "        '[]'::jsonb\n"
        "    )\n"
        f"    FROM jsonb_array_elements({array_expr}) WITH ORDINALITY AS t(elem, ord)\n"
        ")"
    )


def build_raw_payload_scrub_sql() -> str:
    """Build the single UPDATE scrubbing legacy secret keys from ``dalton_channel_inbound_events.raw_payload``."""
    top_arr = sql_text_array(RAW_PAYLOAD_TOP_LEVEL_DROP_KEYS)
    raw_arr = sql_text_array(RAW_PAYLOAD_RAW_SUBOBJECT_DROP_KEYS)
    preds = build_raw_payload_path_predicates()
    any_secret = build_raw_payload_has_any_secret_predicate()
    inflight_skip = build_inflight_unencrypted_media_predicate()

    top_attachments_scrub = _scrub_attachments_array_sql("raw_payload->'attachments'")
    raw_attachments_scrub = _scrub_attachments_array_sql("raw_payload->'raw'->'attachments'")

    step_attachments = (
        "CASE\n"
        f"    WHEN {preds['attachments']}\n"
        "    THEN jsonb_set(\n"
        f"        raw_payload - {top_arr},\n"
        "        '{attachments}',\n"
        f"        {top_attachments_scrub},\n"
        "        false\n"
        "    )\n"
        f"    ELSE raw_payload - {top_arr}\n"
        "END"
    )

    scrubbed_raw_subobject = (
        "CASE\n"
        f"    WHEN {preds['raw_attachments']}\n"
        "    THEN jsonb_set(\n"
        f"        (raw_payload->'raw') - {raw_arr},\n"
        "        '{attachments}',\n"
        f"        {raw_attachments_scrub},\n"
        "        false\n"
        "    )\n"
        f"    ELSE (raw_payload->'raw') - {raw_arr}\n"
        "END"
    )

    full_expr = (
        "CASE\n"
        f"    WHEN ({preds['raw_direct']} OR {preds['raw_attachments']})\n"
        "    THEN jsonb_set(\n"
        f"        {step_attachments},\n"
        "        '{raw}',\n"
        f"        {scrubbed_raw_subobject},\n"
        "        false\n"
        "    )\n"
        f"    ELSE {step_attachments}\n"
        "END"
    )

    return (
        "UPDATE dalton_channel_inbound_events\n"
        f"SET raw_payload = {full_expr}\n"
        "WHERE platform = 'weixin'\n"
        f"  AND {any_secret}\n"
        f"  AND NOT {inflight_skip}"
    )


def build_drop_legacy_identity_columns_sql() -> str:
    """Build the ALTER TABLE statement dropping the 7 legacy WeChat columns from ``dalton_channel_identities``."""
    clauses = ",\n    ".join(
        f"DROP COLUMN IF EXISTS {col}" for col in LEGACY_IDENTITY_DROP_COLUMNS
    )
    return f"ALTER TABLE dalton_channel_identities\n    {clauses}"


def upgrade() -> None:
    # 1. Bound lock wait before both the raw_payload rewrite and DDL (same transaction).
    op.execute("SET LOCAL lock_timeout = '5s'")

    # 2. Rewrite eligible WeChat inbound rows BEFORE acquiring DDL locks.
    op.execute(build_raw_payload_scrub_sql())

    # 3. Drop legacy single-account WeChat tables.
    for table_name in LEGACY_DROP_TABLES:
        op.execute(f"DROP TABLE IF EXISTS {table_name}")

    # 4. Delete legacy WeChat rows from shared identity and bind-code tables
    #    (preserving Feishu / Discord and any other non-WeChat rows).
    op.execute("DELETE FROM dalton_channel_identities WHERE platform = 'weixin'")
    op.execute("DELETE FROM dalton_channel_bind_codes WHERE platform = 'weixin'")

    # 5. Drop the 7 legacy weixin_context_* columns from dalton_channel_identities.
    op.execute(build_drop_legacy_identity_columns_sql())


def downgrade() -> None:
    raise RuntimeError(DOWNGRADE_ERROR_MESSAGE)
