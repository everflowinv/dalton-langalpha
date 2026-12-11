"""Real PostgreSQL integration test for Dalton migration d082 (irreversible legacy WeChat cleanup).

Verifies on an isolated ``*_test`` database upgraded from ``d081`` to ``d082``:
1. Pre-deploy read-only verification script (gates ①② + counts ③④) against real PG.
2. ``d082.upgrade()``:
   - Drops ``dalton_channel_weixin_state`` and ``dalton_channel_weixin_context_tokens``.
   - Deletes all ``platform = 'weixin'`` rows in ``dalton_channel_identities`` and
     ``dalton_channel_bind_codes`` (asserting WeChat bind codes drop to 0) while preserving
     Feishu and Discord identities & bind codes untouched.
   - Drops all 7 legacy ``weixin_context_*`` columns from ``dalton_channel_identities``.
   - Scrubs top-level keys (``weixin_attachments``, ``weixin_context_token``, ``context_token``)
     and nested media secret keys (``aesKeyBase64``, ``aesKeyHex``, ``encryptQueryParam``,
     ``fullUrl``) in ``attachments[]``, ``raw``, and ``raw.attachments[]`` on completed/terminal
     WeChat inbound rows while preserving attachment metadata (``id``, ``filename``, ``mimeType``,
     ``sizeBytes``, etc.) and non-WeChat rows.
   - Skips in-flight WeChat inbound rows (``status`` in non-terminal set, ``fallback_pending``,
     ``command_reply_pending``, ``command_effect_status = 'pending_cancel'``) whose
     ``encrypted_weixin_media_meta IS NULL``, keeping their legacy ``raw_payload`` intact so
     pending attachments remain recoverable.
   - Scrubs in-flight WeChat inbound rows that ALREADY carry ``encrypted_weixin_media_meta``,
     keeping the encrypted column intact so recovery decrypts the attachment metadata cleanly.
3. Post-deploy read-only verification script confirms logical cleanup with preserved Feishu/Discord counts.
4. ``d082.downgrade()`` raises ``RuntimeError`` unconditionally.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from pathlib import Path
from uuid import uuid4

from alembic import command
import psycopg
from psycopg.rows import dict_row
import pytest

from src.dalton.migrations.versions import (
    d082_drop_legacy_weixin_single_account as d082,
)
from tests.integration.dalton._isolated_migration_db import async_isolated_dalton_db

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

REPO_ROOT = Path(__file__).resolve().parents[3]
CHECK_SCRIPT = REPO_ROOT / "scripts/dalton/ops/prod/check_d082_legacy_weixin_readonly.py"


def _load_check_module():
    spec = importlib.util.spec_from_file_location("check_d082_legacy_weixin_readonly", CHECK_SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def test_d082_drop_legacy_weixin_single_account_real_pg(test_db_uri: str) -> None:
    enc_key = os.environ.get("BYOK_ENCRYPTION_KEY", "").strip() or "d082-real-pg-test-encryption-key!!"
    check_mod = _load_check_module()

    async with async_isolated_dalton_db(
        test_db_uri, target_revision="d081", prefix="d082_mig"
    ) as (iso_dsn, dalton_cfg):
        prefix = f"d082_{uuid4().hex[:8]}"
        admin_uid = f"{prefix}_admin"
        feishu_uid = f"{prefix}_feishu"
        discord_uid = f"{prefix}_discord"
        bot_id = f"{prefix}_bot@im.wechat"
        wx_uid = f"{prefix}_wx@im.wechat"
        account_id = str(uuid4())

        mid_completed = f"{bot_id}:completed"
        mid_inflight_unenc_pending = f"{bot_id}:inflight_pending"
        mid_inflight_unenc_cancel = f"{bot_id}:inflight_cancel"
        mid_inflight_unenc_hitl = f"{bot_id}:inflight_hitl"
        mid_inflight_encrypted = f"{bot_id}:inflight_encrypted"
        mid_feishu = f"feishu:{prefix}:m1"

        encrypted_att_payload = [
            {
                "id": "enc-att-1",
                "filename": "deck.pdf",
                "mimeType": "application/pdf",
                "sizeBytes": 4096,
                "aesKeyBase64": "encrypted-media-b64",
                "encryptQueryParam": "encrypted-media-qp",
            }
        ]

        with psycopg.connect(iso_dsn, autocommit=False, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                # 1. Seed active multi-account row + current token row (satisfies pre-deploy gates ①②)
                cur.execute(
                    """
                    INSERT INTO dalton_channel_weixin_accounts (
                        account_id, user_id, ilink_bot_id, ilink_user_id,
                        encrypted_bot_token, status, bot_generation
                    )
                    VALUES (%s::uuid, %s, %s, %s, pgp_sym_encrypt('bot-tok', %s), 'active', 2)
                    """,
                    (account_id, admin_uid, bot_id, wx_uid, enc_key),
                )
                cur.execute(
                    """
                    INSERT INTO dalton_channel_weixin_account_tokens (
                        account_id, ilink_bot_id, bot_generation, platform_user_id,
                        encrypted_context_token, seq
                    )
                    VALUES (%s::uuid, %s, 2, %s, pgp_sym_encrypt('ctx-new', %s), 10)
                    """,
                    (account_id, bot_id, wx_uid, enc_key),
                )

                # 2. Seed legacy single-account tables (including plaintext QR & context token)
                cur.execute(
                    """
                    INSERT INTO dalton_channel_weixin_state (
                        singleton_id, ilink_bot_id, owner_user_id, encrypted_bot_token,
                        bot_generation, ilink_user_id, login_qrcode, login_qrcode_img_content,
                        login_confirmed_result, updated_at, login_updated_at
                    )
                    VALUES (
                        1, %s, %s, pgp_sym_encrypt('legacy-bot-tok', %s),
                        1, %s, 'legacy-plain-qr', 'data:image/png;base64,abc',
                        '{"connected": true}'::jsonb, NOW() - INTERVAL '14 days', NOW() - INTERVAL '14 days'
                    )
                    """,
                    (bot_id, admin_uid, enc_key, wx_uid),
                )
                cur.execute(
                    """
                    INSERT INTO dalton_channel_weixin_context_tokens (
                        ilink_bot_id, bot_generation, platform_user_id,
                        encrypted_context_token, seq, updated_at
                    )
                    VALUES (%s, 1, %s, pgp_sym_encrypt('legacy-ctx', %s), 5, NOW() - INTERVAL '14 days')
                    """,
                    (bot_id, wx_uid, enc_key),
                )

                # 3. Seed identities & bind codes for WeChat (to delete) + Feishu/Discord (to preserve)
                cur.execute(
                    """
                    INSERT INTO dalton_channel_identities (
                        user_id, platform, platform_user_id, platform_username,
                        weixin_context_token, encrypted_weixin_context_token,
                        weixin_context_bot_id, weixin_context_bot_generation,
                        weixin_context_seq, weixin_context_seq_source, weixin_context_updated_at
                    )
                    VALUES (
                        %s, 'weixin', %s, 'legacy-wx',
                        'plain-ctx', pgp_sym_encrypt('enc-ctx', %s),
                        %s, 1, 5, 'protocol', NOW() - INTERVAL '14 days'
                    )
                    """,
                    (admin_uid, wx_uid, enc_key, bot_id),
                )
                cur.execute(
                    """
                    INSERT INTO dalton_channel_identities (user_id, platform, platform_user_id, platform_username)
                    VALUES
                        (%s, 'feishu', %s, 'feishu-user'),
                        (%s, 'discord', %s, 'discord-user')
                    """,
                    (feishu_uid, f"ou_{prefix}", discord_uid, f"dc_{prefix}"),
                )
                cur.execute(
                    """
                    INSERT INTO dalton_channel_bind_codes (code_hash, user_id, platform, expires_at, used_at)
                    VALUES
                        (%s, %s, 'weixin', NOW() + INTERVAL '1 hour', NULL),
                        (%s, %s, 'weixin', NOW() - INTERVAL '1 day', NOW() - INTERVAL '1 day'),
                        (%s, %s, 'feishu', NOW() + INTERVAL '1 hour', NULL),
                        (%s, %s, 'discord', NOW() + INTERVAL '1 hour', NULL)
                    """,
                    (
                        f"wx_act_{uuid4().hex}",
                        admin_uid,
                        f"wx_used_{uuid4().hex}",
                        admin_uid,
                        f"fs_act_{uuid4().hex}",
                        feishu_uid,
                        f"dc_act_{uuid4().hex}",
                        discord_uid,
                    ),
                )

                # 4. Seed inbound events:
                # 4a) Completed WeChat row with secrets across top-level, attachments[], raw, raw.attachments[]
                completed_payload = {
                    "platform_user_id": wx_uid,
                    "text": "hello completed",
                    "weixin_attachments": [{"id": "att1", "aesKeyHex": "top-wx-hex"}],
                    "weixin_context_token": "top-wx-ctx",
                    "context_token": "top-ctx",
                    "attachments": [
                        {
                            "id": "att-1",
                            "filename": "report.pdf",
                            "mimeType": "application/pdf",
                            "sizeBytes": 1234,
                            "kind": "file",
                            "aesKeyBase64": "att-b64",
                            "aesKeyHex": "att-hex",
                            "encryptQueryParam": "att-qp",
                            "fullUrl": "https://cdn.example/att",
                        }
                    ],
                    "raw": {
                        "note": "keep-raw-note",
                        "context_token": "raw-ctx",
                        "weixin_context_token": "raw-wx-ctx",
                        "weixin_attachments": [{"aesKeyHex": "raw-wx-att"}],
                        "aesKeyBase64": "raw-b64",
                        "aesKeyHex": "raw-hex",
                        "encryptQueryParam": "raw-qp",
                        "fullUrl": "https://cdn.example/raw",
                        "attachments": [
                            {
                                "id": "raw-att-1",
                                "filename": "chart.png",
                                "mimeType": "image/png",
                                "sizeBytes": 567,
                                "aesKeyHex": "nested-hex",
                                "fullUrl": "https://cdn.example/nested",
                            }
                        ],
                    },
                }
                cur.execute(
                    """
                    INSERT INTO dalton_channel_inbound_events (
                        platform, message_id, request_key, dalton_user_id,
                        chat_type, chat_address, thread_scope_key, status,
                        fallback_pending, command_reply_pending, command_effect_status,
                        raw_payload, encrypted_weixin_media_meta
                    )
                    VALUES (
                        'weixin', %s, %s::uuid, %s,
                        'dm', 'weixin:@me', %s, 'completed',
                        FALSE, FALSE, NULL,
                        %s::jsonb, NULL
                    )
                    """,
                    (mid_completed, str(uuid4()), admin_uid, f"dm:{wx_uid}", json.dumps(completed_payload)),
                )

                # 4b) In-flight WeChat row (status='pending', encrypted_weixin_media_meta IS NULL) -> MUST BE SKIPPED
                inflight_unenc_payload = {
                    "platform_user_id": wx_uid,
                    "text": "inflight unencrypted",
                    "weixin_attachments": [{"id": "pending-1", "aesKeyHex": "keep-pending-hex"}],
                    "attachments": [
                        {
                            "id": "pending-1",
                            "filename": "pending.png",
                            "mimeType": "image/png",
                            "sizeBytes": 88,
                            "aesKeyHex": "keep-pending-hex",
                            "encryptQueryParam": "keep-pending-qp",
                        }
                    ],
                }
                cur.execute(
                    """
                    INSERT INTO dalton_channel_inbound_events (
                        platform, message_id, request_key, dalton_user_id,
                        chat_type, chat_address, thread_scope_key, status,
                        fallback_pending, command_reply_pending, command_effect_status,
                        raw_payload, encrypted_weixin_media_meta
                    )
                    VALUES (
                        'weixin', %s, %s::uuid, %s,
                        'dm', 'weixin:@me', %s, 'pending',
                        FALSE, FALSE, NULL,
                        %s::jsonb, NULL
                    )
                    """,
                    (
                        mid_inflight_unenc_pending,
                        str(uuid4()),
                        admin_uid,
                        f"dm:{wx_uid}",
                        json.dumps(inflight_unenc_payload),
                    ),
                )

                # 4c) Terminal status BUT command_effect_status='pending_cancel' and encrypted_weixin_media_meta IS NULL -> MUST BE SKIPPED
                cur.execute(
                    """
                    INSERT INTO dalton_channel_inbound_events (
                        platform, message_id, request_key, dalton_user_id,
                        chat_type, chat_address, thread_scope_key, status,
                        fallback_pending, command_reply_pending, command_effect_status,
                        raw_payload, encrypted_weixin_media_meta
                    )
                    VALUES (
                        'weixin', %s, %s::uuid, %s,
                        'dm', 'weixin:@me', %s, 'completed',
                        FALSE, FALSE, 'pending_cancel',
                        %s::jsonb, NULL
                    )
                    """,
                    (
                        mid_inflight_unenc_cancel,
                        str(uuid4()),
                        admin_uid,
                        f"dm:{wx_uid}",
                        json.dumps({"context_token": "keep-cancel-tok"}),
                    ),
                )

                # 4c-2) In-flight WeChat row (status='hitl_claimed', encrypted_weixin_media_meta IS NULL) -> MUST BE SKIPPED
                inflight_hitl_payload = {
                    "platform_user_id": wx_uid,
                    "text": "inflight hitl_claimed",
                    "context_token": "keep-hitl-ctx",
                    "weixin_attachments": [{"id": "hitl-1", "aesKeyHex": "keep-hitl-hex"}],
                    "attachments": [
                        {
                            "id": "hitl-1",
                            "filename": "hitl.png",
                            "mimeType": "image/png",
                            "sizeBytes": 99,
                            "aesKeyHex": "keep-hitl-hex",
                            "encryptQueryParam": "keep-hitl-qp",
                        }
                    ],
                }
                cur.execute(
                    """
                    INSERT INTO dalton_channel_inbound_events (
                        platform, message_id, request_key, dalton_user_id,
                        chat_type, chat_address, thread_scope_key, status,
                        fallback_pending, command_reply_pending, command_effect_status,
                        raw_payload, encrypted_weixin_media_meta
                    )
                    VALUES (
                        'weixin', %s, %s::uuid, %s,
                        'dm', 'weixin:@me', %s, 'hitl_claimed',
                        FALSE, FALSE, NULL,
                        %s::jsonb, NULL
                    )
                    """,
                    (
                        mid_inflight_unenc_hitl,
                        str(uuid4()),
                        admin_uid,
                        f"dm:{wx_uid}",
                        json.dumps(inflight_hitl_payload),
                    ),
                )

                # 4d) In-flight WeChat row WITH encrypted_weixin_media_meta -> raw_payload scrubbed, encrypted column preserved
                inflight_enc_payload = {
                    "platform_user_id": wx_uid,
                    "text": "inflight encrypted",
                    "weixin_attachments": encrypted_att_payload,
                    "attachments": encrypted_att_payload,
                }
                cur.execute(
                    """
                    INSERT INTO dalton_channel_inbound_events (
                        platform, message_id, request_key, dalton_user_id,
                        chat_type, chat_address, thread_scope_key, status,
                        fallback_pending, command_reply_pending, command_effect_status,
                        raw_payload, encrypted_weixin_media_meta
                    )
                    VALUES (
                        'weixin', %s, %s::uuid, %s,
                        'dm', 'weixin:@me', %s, 'streaming',
                        FALSE, FALSE, NULL,
                        %s::jsonb, pgp_sym_encrypt(%s, %s)
                    )
                    """,
                    (
                        mid_inflight_encrypted,
                        str(uuid4()),
                        admin_uid,
                        f"dm:{wx_uid}",
                        json.dumps(inflight_enc_payload),
                        json.dumps(encrypted_att_payload),
                        enc_key,
                    ),
                )

                # 4e) Non-WeChat (Feishu) inbound row -> untouched
                feishu_payload = {
                    "text": "feishu msg",
                    "attachments": [{"id": "f1", "filename": "f.pdf", "fullUrl": "https://feishu.example/file"}],
                }
                cur.execute(
                    """
                    INSERT INTO dalton_channel_inbound_events (
                        platform, message_id, request_key, dalton_user_id,
                        chat_type, chat_address, thread_scope_key, status,
                        fallback_pending, raw_payload
                    )
                    VALUES (
                        'feishu', %s, %s::uuid, %s,
                        'dm', 'feishu:@me', %s, 'completed',
                        FALSE, %s::jsonb
                    )
                    """,
                    (mid_feishu, str(uuid4()), feishu_uid, f"dm:ou_{prefix}", json.dumps(feishu_payload)),
                )
            conn.commit()

        # Pre-deploy read-only verification against d081 DB
        pre_report = await asyncio.to_thread(
            check_mod.run_readonly_checks, iso_dsn, phase="pre"
        )
        pre_m = pre_report["metrics"]
        assert pre_m["legacy_singleton_uncovered"] == 0
        assert pre_m["active_accounts_missing_token"] == 0
        assert pre_m["weixin_identities"] == 1
        assert pre_m["weixin_bind_codes"] == 2
        assert pre_m["feishu_identities"] == 1
        assert pre_m["discord_identities"] == 1
        assert pre_m["feishu_bind_codes"] == 1
        assert pre_m["discord_bind_codes"] == 1
        assert pre_m["inbound_scrub_eligible_rows"] == 2
        assert pre_m["inflight_unencrypted_secret_rows"] == 3
        assert pre_report["ok"] is False  # flags the 3 unencrypted in-flight rows for review

        # Upgrade d081 -> d082
        await asyncio.to_thread(command.upgrade, dalton_cfg, "d082")

        # Verify schema, row cleanup, retention, raw_payload scrubbing, and in-flight attachment recovery
        with psycopg.connect(iso_dsn, autocommit=True, row_factory=dict_row) as conn:
            with conn.cursor() as cur:
                # Dropped tables
                for tbl in d082.LEGACY_DROP_TABLES:
                    cur.execute("SELECT to_regclass(%s) AS reg", (f"public.{tbl}",))
                    assert cur.fetchone()["reg"] is None, f"{tbl} must be dropped"

                # Dropped 7 columns on dalton_channel_identities
                cur.execute(
                    """
                    SELECT column_name
                    FROM information_schema.columns
                    WHERE table_schema = 'public'
                      AND table_name = 'dalton_channel_identities'
                      AND column_name = ANY(%s::text[])
                    """,
                    (list(d082.LEGACY_IDENTITY_DROP_COLUMNS),),
                )
                assert cur.fetchall() == []

                # WeChat identities & bind codes -> 0; Feishu & Discord preserved
                cur.execute(
                    "SELECT platform, user_id, platform_user_id FROM dalton_channel_identities ORDER BY platform"
                )
                identities = cur.fetchall()
                assert [r["platform"] for r in identities] == ["discord", "feishu"]
                assert {r["user_id"] for r in identities} == {discord_uid, feishu_uid}

                cur.execute(
                    "SELECT platform, user_id FROM dalton_channel_bind_codes ORDER BY platform"
                )
                bind_codes = cur.fetchall()
                assert [r["platform"] for r in bind_codes] == ["discord", "feishu"]
                assert {r["user_id"] for r in bind_codes} == {discord_uid, feishu_uid}

                # New multi-account tables untouched
                cur.execute("SELECT COUNT(*) AS n FROM dalton_channel_weixin_accounts WHERE account_id = %s::uuid", (account_id,))
                assert cur.fetchone()["n"] == 1
                cur.execute("SELECT COUNT(*) AS n FROM dalton_channel_weixin_account_tokens WHERE account_id = %s::uuid", (account_id,))
                assert cur.fetchone()["n"] == 1

                # 4a) Completed WeChat row scrubbed cleanly while preserving descriptors
                cur.execute(
                    "SELECT raw_payload FROM dalton_channel_inbound_events WHERE platform = 'weixin' AND message_id = %s",
                    (mid_completed,),
                )
                got_completed = cur.fetchone()["raw_payload"]
                for k in d082.RAW_PAYLOAD_TOP_LEVEL_DROP_KEYS:
                    assert k not in got_completed
                assert got_completed["text"] == "hello completed"
                assert got_completed["attachments"] == [
                    {
                        "id": "att-1",
                        "filename": "report.pdf",
                        "mimeType": "application/pdf",
                        "sizeBytes": 1234,
                        "kind": "file",
                    }
                ]
                assert got_completed["raw"] == {
                    "note": "keep-raw-note",
                    "attachments": [
                        {
                            "id": "raw-att-1",
                            "filename": "chart.png",
                            "mimeType": "image/png",
                            "sizeBytes": 567,
                        }
                    ],
                }

                # 4b, 4c & 4c-2) Unencrypted in-flight rows skipped completely (still recoverable)
                cur.execute(
                    "SELECT raw_payload FROM dalton_channel_inbound_events WHERE platform = 'weixin' AND message_id = %s",
                    (mid_inflight_unenc_pending,),
                )
                assert cur.fetchone()["raw_payload"] == inflight_unenc_payload

                cur.execute(
                    "SELECT raw_payload FROM dalton_channel_inbound_events WHERE platform = 'weixin' AND message_id = %s",
                    (mid_inflight_unenc_cancel,),
                )
                assert cur.fetchone()["raw_payload"] == {"context_token": "keep-cancel-tok"}

                cur.execute(
                    "SELECT raw_payload FROM dalton_channel_inbound_events WHERE platform = 'weixin' AND message_id = %s",
                    (mid_inflight_unenc_hitl,),
                )
                assert cur.fetchone()["raw_payload"] == inflight_hitl_payload

                # 4d) Encrypted in-flight row: raw_payload scrubbed, encrypted_weixin_media_meta decrypts cleanly
                cur.execute(
                    """
                    SELECT raw_payload,
                           pgp_sym_decrypt(encrypted_weixin_media_meta, %s) AS decrypted_media
                    FROM dalton_channel_inbound_events
                    WHERE platform = 'weixin' AND message_id = %s
                    """,
                    (enc_key, mid_inflight_encrypted),
                )
                enc_row = cur.fetchone()
                assert "weixin_attachments" not in enc_row["raw_payload"]
                assert enc_row["raw_payload"]["attachments"] == [
                    {
                        "id": "enc-att-1",
                        "filename": "deck.pdf",
                        "mimeType": "application/pdf",
                        "sizeBytes": 4096,
                    }
                ]
                assert json.loads(enc_row["decrypted_media"]) == encrypted_att_payload

                # 4e) Feishu inbound row untouched
                cur.execute(
                    "SELECT raw_payload FROM dalton_channel_inbound_events WHERE platform = 'feishu' AND message_id = %s",
                    (mid_feishu,),
                )
                assert cur.fetchone()["raw_payload"] == feishu_payload

        # Post-deploy read-only verification passes cleanly and preserves Feishu/Discord baseline
        post_report = await asyncio.to_thread(
            check_mod.run_readonly_checks, iso_dsn, phase="post"
        )
        assert post_report["ok"] is True, post_report
        post_m = post_report["metrics"]
        assert post_m["dropped_tables_remaining"] == 0
        assert post_m["dropped_identity_columns_remaining"] == 0
        assert post_m["weixin_identities"] == 0
        assert post_m["weixin_bind_codes"] == 0
        assert post_m["inbound_scrub_eligible_remaining"] == 0
        assert post_m["inbound_skipped_inflight_secret_rows"] == 3
        assert post_m["feishu_identities"] == pre_m["feishu_identities"]
        assert post_m["discord_identities"] == pre_m["discord_identities"]
        assert post_m["feishu_bind_codes"] == pre_m["feishu_bind_codes"]
        assert post_m["discord_bind_codes"] == pre_m["discord_bind_codes"]

        # Downgrade past d082 raises RuntimeError unconditionally
        with pytest.raises(
            RuntimeError,
            match=r"Legacy single-account WeChat tables and rows were permanently removed; "
            r"downgrading past this revision is unsupported\.",
        ):
            await asyncio.to_thread(command.downgrade, dalton_cfg, "d081")
