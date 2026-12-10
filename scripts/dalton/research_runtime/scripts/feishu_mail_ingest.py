"""Feishu dual-mailbox ingest, physical shadow/prod ledgers, dedupe, and 3-stage commit (§3.2(3), §7.4).

Used by ``market_digest_cli.py`` to support all 7 ``DALTON_MAIL_INGEST_BACKEND`` modes:
- ``legacy_gws`` (default)
- ``shadow_compare`` (prod=legacy_gws, shadow=dual_feishu -> feishu_shadow_ledger.sqlite)
- ``shadow_compare_user_only`` (prod=legacy_gws, shadow=user_only -> feishu_shadow_ledger.sqlite)
- ``feishu_user_only`` (prod=feishu_user_only -> feishu_ledger.sqlite)
- ``feishu_user_prod_plus_public_shadow`` (prod=feishu_user_only -> feishu_ledger.sqlite,
                                           shadow=public_only -> feishu_shadow_ledger.sqlite)
- ``feishu_mail`` (prod=dual_feishu -> feishu_ledger.sqlite)
- ``legacy_gws_plus_feishu_public`` (prod=legacy_gws sales + feishu public funda-ai -> feishu_ledger.sqlite)

Never logs access tokens, refresh tokens, signed URLs, or mail bodies.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from email import policy, utils as email_utils
from email.header import decode_header
from email.parser import BytesParser
import hashlib
import html as html_mod
import json
import logging
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import time
from typing import Any
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

STAGE_PRIMARY_ARCHIVE = 1  # STAGE_FUNDA_CAPTURE (funda-ai) or STAGE_EMAIL_CHUNKS (sales-notes)
STAGE_FUNDA_CAPTURE = STAGE_PRIMARY_ARCHIVE
STAGE_EMAIL_CHUNKS = STAGE_PRIMARY_ARCHIVE
STAGE_IMAGE_QUEUE = 2
STAGE_DIGEST_SNAPSHOT = 4
STAGE_ALL = STAGE_PRIMARY_ARCHIVE | STAGE_IMAGE_QUEUE | STAGE_DIGEST_SNAPSHOT

OVERLAP_48H_MS = 48 * 3600 * 1000
SHADOW_ONLY_LOOKBACK_1H_MS = 1 * 3600 * 1000
TOP_JUNCTION_OVERLAP_10M_MS = 10 * 60 * 1000
DEFAULT_MAX_TOP_PAGES = 25
DEFAULT_MAX_BACKFILL_PAGES = 25
DEFAULT_SHADOW_SCAN_TIMEOUT_SECONDS = 120.0
DEFAULT_MAX_EXPIRED_PAGE_TOKEN_RETRIES = 3
SHADOW_COMPARE_RULES_VERSION = 2

# Feishu cursor/page_token expiration codes (plus generic invalid page_token detection)
_EXPIRED_PAGE_TOKEN_CODES: frozenset[int] = frozenset({1230005, 1230010, 99992402})


class EpochRevokedError(RuntimeError):
    """Raised immediately when the backend reports ``integration_epoch_revoked``."""


_SAFE_REASON_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")


def _safe_reason_token(value: Any) -> str | None:
    """Return ``value`` as a short identifier-like token, or None (never mail content or tokens)."""
    if isinstance(value, bool) or value is None:
        return None
    text = str(value).strip()
    return text if _SAFE_REASON_TOKEN_RE.match(text) else None


class ProxyCallError(RuntimeError):
    """Non-success reply from the read-only mail proxy.

    ``reason_code`` (the proxy's code) and ``reason_note`` (HTTP status, Feishu code,
    transport error type) are identifier-only so callers can persist them with the shift.
    """

    def __init__(
        self,
        code: Any,
        *,
        action: str = "",
        status: Any = None,
        feishu_code: Any = None,
        detail: Any = None,
    ) -> None:
        self.reason_code = _safe_reason_token(code) or "unknown"
        notes = []
        for key, val in (("status", status), ("feishu_code", feishu_code), ("detail", detail)):
            tok = _safe_reason_token(val)
            if tok is not None:
                notes.append(f"{key}={tok}")
        self.reason_note = ";".join(notes)
        prefix = f"{action} failed: " if action else ""
        suffix = f" ({self.reason_note})" if self.reason_note else ""
        super().__init__(f"{prefix}{self.reason_code}{suffix}")

    @classmethod
    def from_response(cls, action: str, resp: Mapping[str, Any], *, default_code: str) -> ProxyCallError:
        return cls(
            _safe_reason_token(resp.get("code")) or default_code,
            action=action,
            status=resp.get("status"),
            feishu_code=resp.get("feishu_code"),
            detail=resp.get("detail"),
        )


class RetryableMessageError(RuntimeError):
    """Raised when a single Feishu message lacks parseable raw .eml, internal_date, or body."""


class ShadowScanTimeoutError(TimeoutError):
    """Raised when a shadow compare scan exceeds its overall deadline."""

    def __init__(
        self,
        message: str = "shadow_scan_timeout",
        *,
        progress: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.progress: dict[str, Any] | None = (
            dict(progress) if isinstance(progress, Mapping) else None
        )


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_rfc_message_id(raw_mid: str | None) -> str:
    """Normalize RFC 2822 Message-ID (strip whitespace and outer angle brackets, lowercase)."""
    text = str(raw_mid or "").strip()
    if not text:
        return ""
    while text.startswith("<") and text.endswith(">") and len(text) >= 2:
        text = text[1:-1].strip()
    return text.lower()


def html_to_text_canonical(html_str: str) -> str:
    """Identical HTML-to-text & whitespace folding shared by Gmail and Feishu paths (§3.2(3))."""
    text = re.sub(r"<style[^>]*>.*?</style>", "", html_str, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<script[^>]*>.*?</script>", "", text, flags=re.DOTALL | re.IGNORECASE)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</(p|div|tr|li|h[1-6])>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<(p|div|tr|li|h[1-6])[^>]*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html_mod.unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


def canonicalize_body_for_hash(body_text: str) -> str:
    """Canonicalize email body text for cross-channel SHA-256 fallback deduplication."""
    text = str(body_text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


def canonical_body_sha256(body_text: str) -> str:
    return hashlib.sha256(canonicalize_body_for_hash(body_text).encode("utf-8")).hexdigest()


def compute_mail_dedupe_key(
    rfc_message_id: str | None, body_text: str
) -> tuple[str, str, str]:
    """Return ``(dedupe_key, normalized_rfc_id, body_sha256)`` per §3.2(3) item 2."""
    norm_rfc = normalize_rfc_message_id(rfc_message_id)
    body_sha = canonical_body_sha256(body_text)
    if norm_rfc:
        return f"rfc:{norm_rfc}", norm_rfc, body_sha
    return f"sha256:{body_sha}", "", body_sha


def strip_chunk_email_prefix(chunk_content: str) -> str:
    """Strip ``chunk_email``'s ``From: ...\\nSubject: ...\\n\\n`` prefix to recover raw body text."""
    return re.sub(r"^From: [^\n]*\nSubject: [^\n]*\n\n", "", str(chunk_content or ""), count=1)


# ---------------------------------------------------------------------------
# Cross-channel deduplication table in vectors.db
# ---------------------------------------------------------------------------


def ensure_batch_commit_table(conn: sqlite3.Connection) -> None:
    """Ensure ``email_batch_commits`` table and ``email_chunks.batch_id`` column exist.

    Reader queries and recovery BOTH rely exclusively on ``email_batch_commits`` (written
    only after the SQLite data transaction commits) as the single persisted batch commit record.
    """
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS email_batch_commits (
            batch_id TEXT PRIMARY KEY,
            ingest_backend TEXT NOT NULL,
            bound_provider_account_id TEXT NOT NULL DEFAULT '',
            bound_auth_epoch INTEGER NOT NULL DEFAULT 0,
            execution_id TEXT NOT NULL DEFAULT '',
            date_str TEXT NOT NULL DEFAULT '',
            period TEXT NOT NULL DEFAULT '',
            committed_at TEXT NOT NULL,
            snapshot_published INTEGER NOT NULL DEFAULT 1
        )
        """
    )
    try:
        commit_cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(email_batch_commits)").fetchall()
        }
        if commit_cols and "execution_id" not in commit_cols:
            conn.execute(
                "ALTER TABLE email_batch_commits ADD COLUMN execution_id TEXT NOT NULL DEFAULT ''"
            )
        if commit_cols and "snapshot_published" not in commit_cols:
            conn.execute(
                "ALTER TABLE email_batch_commits ADD COLUMN snapshot_published INTEGER NOT NULL DEFAULT 1"
            )
    except sqlite3.Error:
        pass
    try:
        cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(email_chunks)").fetchall()
        }
        if cols and "batch_id" not in cols:
            conn.execute("ALTER TABLE email_chunks ADD COLUMN batch_id TEXT")
    except sqlite3.Error:
        pass
    conn.commit()


def record_batch_commit(
    conn: sqlite3.Connection,
    *,
    batch_id: str,
    ingest_backend: str,
    bound_provider_account_id: str = "",
    bound_auth_epoch: int = 0,
    execution_id: str = "",
    date_str: str = "",
    period: str = "",
    snapshot_published: bool | int = True,
    commit: bool = True,
) -> None:
    """Persist the single durable batch commit record in ``email_batch_commits``."""
    pub_flag = 1 if snapshot_published else 0
    conn.execute(
        """
        INSERT INTO email_batch_commits (
            batch_id, ingest_backend, bound_provider_account_id,
            bound_auth_epoch, execution_id, date_str, period, committed_at, snapshot_published
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(batch_id) DO UPDATE SET
            ingest_backend = excluded.ingest_backend,
            bound_provider_account_id = excluded.bound_provider_account_id,
            bound_auth_epoch = excluded.bound_auth_epoch,
            execution_id = excluded.execution_id,
            date_str = excluded.date_str,
            period = excluded.period,
            committed_at = excluded.committed_at,
            snapshot_published = MAX(email_batch_commits.snapshot_published, excluded.snapshot_published)
        """,
        (
            str(batch_id),
            str(ingest_backend),
            str(bound_provider_account_id or ""),
            int(bound_auth_epoch or 0),
            str(execution_id or ""),
            str(date_str or ""),
            str(period or ""),
            utc_now_iso(),
            pub_flag,
        ),
    )
    if commit:
        conn.commit()


def mark_batch_snapshot_published(
    conn: sqlite3.Connection,
    batch_id: str,
    *,
    commit: bool = True,
) -> None:
    """Mark a committed batch's formal snapshot as published so its dedupe rows take effect."""
    bid = str(batch_id or "").strip()
    if not bid:
        return
    ensure_batch_commit_table(conn)
    conn.execute(
        "UPDATE email_batch_commits SET snapshot_published = 1 WHERE batch_id = ?",
        (bid,),
    )
    if commit:
        conn.commit()


def get_batch_commit(
    conn: sqlite3.Connection,
    batch_id: str,
) -> dict[str, Any] | None:
    """Read a persisted batch commit record from ``email_batch_commits``."""
    bid = str(batch_id or "").strip()
    if not bid:
        return None
    try:
        cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(email_batch_commits)").fetchall()
        }
        if not cols:
            return None
        exec_expr = "execution_id" if "execution_id" in cols else "'' AS execution_id"
        pub_expr = "snapshot_published" if "snapshot_published" in cols else "1 AS snapshot_published"
        row = conn.execute(
            f"""
            SELECT batch_id, ingest_backend, bound_provider_account_id,
                   bound_auth_epoch, {exec_expr}, date_str, period, committed_at, {pub_expr}
            FROM email_batch_commits
            WHERE batch_id = ?
            """,
            (bid,),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    return {
        "batch_id": str(row[0] or ""),
        "ingest_backend": str(row[1] or ""),
        "bound_provider_account_id": str(row[2] or ""),
        "bound_auth_epoch": int(row[3] or 0),
        "execution_id": str(row[4] or ""),
        "date_str": str(row[5] or ""),
        "period": str(row[6] or ""),
        "committed_at": str(row[7] or ""),
        "snapshot_published": bool(row[8]),
    }


def is_dedupe_batch_published(
    conn: sqlite3.Connection,
    batch_id: str | None,
    *,
    source_channel: str = "",
    unpublished_batch_ids: Sequence[str] | set[str] | frozenset[str] = (),
) -> bool:
    """Return True iff a dedupe row is eligible to suppress cross-channel ingest/relabel.

    Rows tagged with a ``batch_id`` take effect ONLY when:
      1. ``batch_id`` is NOT in ``unpublished_batch_ids`` (surviving unpromoted candidate), AND
      2. ``email_batch_commits`` contains ``batch_id`` with ``snapshot_published == True``.
    Legacy rows without ``batch_id`` (e.g. historical ``legacy_gws_backfill``) stay effective.
    """
    _ = source_channel
    bid = str(batch_id or "").strip()
    if not bid:
        return True
    unpub = {str(b).strip() for b in (unpublished_batch_ids or ()) if str(b).strip()}
    if bid in unpub:
        return False
    rec = get_batch_commit(conn, bid)
    if rec is None:
        return False
    return bool(rec.get("snapshot_published"))


def ensure_dedupe_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ingested_mail_dedupe (
            dedupe_key TEXT PRIMARY KEY,
            gmail_email_id TEXT,
            rfc_message_id TEXT,
            body_sha256 TEXT,
            source_channel TEXT NOT NULL,
            source_msg_id TEXT,
            ingested_at TEXT NOT NULL,
            batch_id TEXT DEFAULT ''
        )
        """
    )
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(ingested_mail_dedupe)").fetchall()}
    if "batch_id" not in cols:
        conn.execute("ALTER TABLE ingested_mail_dedupe ADD COLUMN batch_id TEXT DEFAULT ''")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ingested_mail_dedupe_rfc ON ingested_mail_dedupe(rfc_message_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ingested_mail_dedupe_sha ON ingested_mail_dedupe(body_sha256)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ingested_mail_dedupe_gmail ON ingested_mail_dedupe(gmail_email_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ingested_mail_dedupe_batch ON ingested_mail_dedupe(batch_id)"
    )
    conn.commit()


def lookup_ingested_dedupe(
    conn: sqlite3.Connection,
    *,
    rfc_message_id: str | None,
    body_sha256: str,
) -> dict[str, Any] | None:
    """Look up cross-channel dedupe entry: prefer ``rfc:<id>``, fall back to ``sha256:<hex>``."""
    ensure_dedupe_table(conn)
    norm_rfc = normalize_rfc_message_id(rfc_message_id)
    if norm_rfc:
        row = conn.execute(
            "SELECT dedupe_key, gmail_email_id, rfc_message_id, body_sha256, source_channel, source_msg_id, batch_id "
            "FROM ingested_mail_dedupe WHERE dedupe_key = ?",
            (f"rfc:{norm_rfc}",),
        ).fetchone()
        if row is not None:
            return {
                "dedupe_key": row[0],
                "gmail_email_id": row[1],
                "rfc_message_id": row[2],
                "body_sha256": row[3],
                "source_channel": row[4],
                "source_msg_id": row[5],
                "batch_id": str(row[6] or ""),
            }
    if body_sha256:
        row = conn.execute(
            "SELECT dedupe_key, gmail_email_id, rfc_message_id, body_sha256, source_channel, source_msg_id, batch_id "
            "FROM ingested_mail_dedupe WHERE dedupe_key = ? OR (rfc_message_id = '' AND body_sha256 = ?)",
            (f"sha256:{body_sha256}", body_sha256),
        ).fetchone()
        if row is not None:
            return {
                "dedupe_key": row[0],
                "gmail_email_id": row[1],
                "rfc_message_id": row[2],
                "body_sha256": row[3],
                "source_channel": row[4],
                "source_msg_id": row[5],
                "batch_id": str(row[6] or ""),
            }
    return None


def record_ingested_dedupe(
    conn: sqlite3.Connection,
    *,
    dedupe_key: str,
    gmail_email_id: str | None,
    rfc_message_id: str,
    body_sha256: str,
    source_channel: str,
    source_msg_id: str,
    batch_id: str = "",
    commit: bool = True,
) -> None:
    if commit:
        ensure_dedupe_table(conn)
    clean_bid = str(batch_id or "").strip()
    vals = (
        gmail_email_id,
        rfc_message_id,
        body_sha256,
        source_channel,
        source_msg_id,
        utc_now_iso(),
        clean_bid,
    )
    row = conn.execute(
        "SELECT batch_id, source_channel FROM ingested_mail_dedupe WHERE dedupe_key = ?",
        (dedupe_key,),
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO ingested_mail_dedupe (dedupe_key, gmail_email_id, rfc_message_id, "
            "body_sha256, source_channel, source_msg_id, ingested_at, batch_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (dedupe_key, *vals),
        )
    elif str(row[0] or "").strip() and not is_dedupe_batch_published(
        conn, str(row[0]), source_channel=str(row[1] or "")
    ):
        conn.execute(
            "UPDATE ingested_mail_dedupe SET gmail_email_id = ?, rfc_message_id = ?, "
            "body_sha256 = ?, source_channel = ?, source_msg_id = ?, ingested_at = ?, "
            "batch_id = ? WHERE dedupe_key = ?",
            (*vals, dedupe_key),
        )
    if commit:
        conn.commit()


def rollback_candidate_gmail_dedupe(
    conn: sqlite3.Connection,
    *,
    batch_id: str = "",
    gmail_email_ids: Sequence[str] = (),
    keep_email_ids: Sequence[str] | set[str] | frozenset[str] = (),
    commit: bool = True,
) -> int:
    """Remove Gmail dedupe rows belonging strictly to a rejected candidate batch.

    When ``batch_id`` is provided, ONLY rows tagged with that exact ``batch_id``
    are removed (preserving any ID in ``keep_email_ids``) — never issuing an
    unscoped second delete by email ID that could erase another published batch's
    dedupe records. Legacy rows without ``batch_id`` are only touched when no
    ``batch_id`` is available, and strictly scoped to ``COALESCE(batch_id, '') = ''``.
    """
    ensure_dedupe_table(conn)
    keep = {str(eid).strip() for eid in keep_email_ids if str(eid).strip()}
    deleted = 0
    bid = str(batch_id or "").strip()
    if bid:
        rows = conn.execute(
            "SELECT dedupe_key, gmail_email_id, source_msg_id FROM ingested_mail_dedupe "
            "WHERE source_channel = 'legacy_gws' AND batch_id = ?",
            (bid,),
        ).fetchall()
        for row in rows:
            dkey = str(row[0] or "")
            gid = str(row[1] or "").strip()
            smid = str(row[2] or "").strip()
            if (gid and gid in keep) or (smid and smid in keep):
                continue
            cur = conn.execute(
                "DELETE FROM ingested_mail_dedupe WHERE dedupe_key = ? AND batch_id = ?",
                (dkey, bid),
            )
            deleted += int(cur.rowcount or 0)
    else:
        for raw_gid in gmail_email_ids:
            gid = str(raw_gid or "").strip()
            if not gid or gid in keep:
                continue
            cur = conn.execute(
                "DELETE FROM ingested_mail_dedupe "
                "WHERE source_channel = 'legacy_gws' AND COALESCE(batch_id, '') = '' "
                "AND (gmail_email_id = ? OR source_msg_id = ?)",
                (gid, gid),
            )
            deleted += int(cur.rowcount or 0)
    if commit and deleted > 0:
        conn.commit()
    return deleted


def _is_structured_gmail_404_payload(obj: Any) -> bool:
    """Return True iff ``obj`` is a structured Google/Gmail API 404 NOT_FOUND error payload."""
    if not isinstance(obj, Mapping):
        return False
    err = obj.get("error") if isinstance(obj.get("error"), Mapping) else obj
    if not isinstance(err, Mapping):
        return False
    code = err.get("code")
    if isinstance(code, bool) or code != 404:
        return False
    status = str(err.get("status") or "").strip().upper()
    if status == "NOT_FOUND":
        return True
    errors_list = err.get("errors")
    if isinstance(errors_list, list):
        for item in errors_list:
            if not isinstance(item, Mapping):
                continue
            reason = str(item.get("reason") or "").strip()
            domain = str(item.get("domain") or "").strip().lower()
            if reason == "notFound" and domain in ("", "global", "gmail"):
                return True
    return False


def _is_gmail_message_not_found_error(exc: BaseException) -> bool:
    """Return True ONLY for a structured Gmail message 404 error.

    Unstructured error text containing ``not found`` or ``404`` (e.g. missing local binary or
    dependency), OS/filesystem errors, and transient API errors (429/timeout/401/403/5xx)
    MUST return False so they stay retryable rather than silently degrading to a hash key.
    """
    if isinstance(exc, OSError):
        return False
    for attr in ("error_payload", "response_json", "body", "payload"):
        val = getattr(exc, attr, None)
        if _is_structured_gmail_404_payload(val):
            return True

    status_code = getattr(exc, "status_code", None)
    if status_code is None:
        status_code = getattr(exc, "code", None)
    if not isinstance(status_code, bool) and isinstance(status_code, int):
        if status_code != 404:
            return False
        # Structured 404 on a non-OSError exception: if reason/status present, verify notFound/NOT_FOUND
        reason = getattr(exc, "reason", None)
        api_status = getattr(exc, "status", None)
        if reason is not None and str(reason).strip() not in ("", "notFound", "NOT_FOUND"):
            return False
        if api_status is not None and str(api_status).strip().upper() not in ("", "NOT_FOUND"):
            return False
        return True

    # Check if the exception message embeds a structured Google API JSON error object (e.g. from gws CLI)
    text = str(exc or "")
    decoder = json.JSONDecoder()
    idx = text.find("{")
    while idx != -1:
        try:
            parsed, _end = decoder.raw_decode(text, idx)
            if _is_structured_gmail_404_payload(parsed):
                return True
        except Exception:
            pass
        idx = text.find("{", idx + 1)
    return False


def extract_valid_gmail_headers(meta: Any) -> list[Mapping[str, Any]] | None:
    """Return validated Gmail metadata headers list, or None if response is incomplete/malformed."""
    if not isinstance(meta, Mapping):
        return None
    payload = meta.get("payload")
    if not isinstance(payload, Mapping):
        return None
    raw_headers = payload.get("headers")
    if not isinstance(raw_headers, list) or not raw_headers:
        return None
    valid: list[Mapping[str, Any]] = []
    for h in raw_headers:
        if not isinstance(h, Mapping):
            return None
        name = h.get("name")
        if not isinstance(name, str) or not name.strip():
            return None
        value = h.get("value")
        if not isinstance(value, str):
            return None
        valid.append(h)
    return valid


_extract_valid_gmail_headers = extract_valid_gmail_headers


def backfill_dedupe_keys(
    conn: sqlite3.Connection,
    *,
    gws_get_metadata_fn: Callable[[str], Mapping[str, Any]],
) -> dict[str, Any]:
    """Idempotent two-level backfill of ``ingested_mail_dedupe`` from existing ``email_chunks`` (§3.2(3) item 2).

    Level 1: fetch RFC ``Message-ID`` via ``gws`` metadata get for each distinct ``email_id``,
             backfill ``email_chunks.message_id``, and insert ``rfc:<normalized_id>``.
             Existing hash-fallback rows (``sha256:...`` without ``rfc_message_id``) remain
             eligible for Level 1 upgrade to a standard RFC key.
    Level 2: ONLY when Gmail confirms the message does not exist (404) or valid metadata
             genuinely has no ``Message-ID`` header, reconstruct full body by stripping
             ``chunk_email``'s ``From:/Subject:`` prefix and insert ``sha256:<canonical_body_sha256>``.
             Transient failures (rate limit, timeout, temporary auth failure) are left retryable
             and NEVER downgraded to a hash fallback key.
    """
    ensure_dedupe_table(conn)
    rows = conn.execute(
        """
        SELECT DISTINCT email_id
        FROM email_chunks
        WHERE email_id IS NOT NULL AND TRIM(email_id) <> ''
        ORDER BY email_id
        """
    ).fetchall()
    total = len(rows)
    already_present = 0
    backfilled_rfc = 0
    upgraded_rfc = 0
    backfilled_sha256 = 0
    retryable_errors = 0
    errors = 0

    for (email_id,) in rows:
        eid = str(email_id).strip()
        # Skip manual sales-notes doc_keys (not Gmail message IDs)
        if eid.startswith("note:") or eid.startswith("feishu:") or eid.startswith("mbox-"):
            continue
        existing_rows = conn.execute(
            "SELECT dedupe_key, rfc_message_id FROM ingested_mail_dedupe WHERE gmail_email_id = ? OR source_msg_id = ?",
            (eid, eid),
        ).fetchall()
        has_rfc_key = any(
            str(r[0] or "").startswith("rfc:") or bool(str(r[1] or "").strip())
            for r in existing_rows
        )
        if has_rfc_key:
            already_present += 1
            continue
        has_existing_sha = any(str(r[0] or "").startswith("sha256:") for r in existing_rows)

        # Check if email_chunks already has a normalized RFC Message-ID stored
        chunk_rows = conn.execute(
            "SELECT message_id, content FROM email_chunks WHERE email_id = ? ORDER BY chunk_index ASC, id ASC",
            (eid,),
        ).fetchall()
        existing_mid = ""
        body_parts: list[str] = []
        for mid_val, content_val in chunk_rows:
            if not existing_mid and mid_val:
                existing_mid = normalize_rfc_message_id(str(mid_val))
            body_parts.append(strip_chunk_email_prefix(str(content_val or "")))
        reconstructed_body = "\n\n".join(p for p in body_parts if p)
        body_sha = canonical_body_sha256(reconstructed_body)

        norm_rfc = existing_mid
        confirmed_missing_or_no_header = False
        if not norm_rfc:
            try:
                meta = gws_get_metadata_fn(eid)
            except Exception as exc:
                if _is_gmail_message_not_found_error(exc):
                    confirmed_missing_or_no_header = True
                else:
                    # Transient failure (rate limit, timeout, temporary auth failure, etc.):
                    # keep retryable; never downgrade to a hash key.
                    retryable_errors += 1
                    errors += 1
                    continue
            else:
                valid_headers = _extract_valid_gmail_headers(meta)
                if valid_headers is not None:
                    for h in valid_headers:
                        if str(h.get("name") or "").lower() == "message-id":
                            norm_rfc = normalize_rfc_message_id(str(h.get("value") or ""))
                            break
                    if not norm_rfc:
                        confirmed_missing_or_no_header = True
                else:
                    retryable_errors += 1
                    errors += 1
                    continue

        if norm_rfc:
            conn.execute(
                "UPDATE email_chunks SET message_id = ? WHERE email_id = ? AND (message_id IS NULL OR TRIM(message_id) = '')",
                (norm_rfc, eid),
            )
            record_ingested_dedupe(
                conn,
                dedupe_key=f"rfc:{norm_rfc}",
                gmail_email_id=eid,
                rfc_message_id=norm_rfc,
                body_sha256=body_sha,
                source_channel="legacy_gws_backfill",
                source_msg_id=eid,
            )
            if has_existing_sha:
                conn.execute(
                    """
                    UPDATE ingested_mail_dedupe
                    SET rfc_message_id = ?
                    WHERE (gmail_email_id = ? OR source_msg_id = ?)
                      AND dedupe_key LIKE 'sha256:%'
                    """,
                    (norm_rfc, eid, eid),
                )
                conn.commit()
                upgraded_rfc += 1
            backfilled_rfc += 1
        elif confirmed_missing_or_no_header:
            if has_existing_sha:
                already_present += 1
            elif reconstructed_body:
                record_ingested_dedupe(
                    conn,
                    dedupe_key=f"sha256:{body_sha}",
                    gmail_email_id=eid,
                    rfc_message_id="",
                    body_sha256=body_sha,
                    source_channel="legacy_gws_backfill",
                    source_msg_id=eid,
                )
                backfilled_sha256 += 1
            else:
                errors += 1
        else:
            retryable_errors += 1
            errors += 1

    return {
        "ok": retryable_errors == 0 and errors == 0,
        "total_email_ids": total,
        "already_present": already_present,
        "backfilled_rfc": backfilled_rfc,
        "upgraded_rfc": upgraded_rfc,
        "backfilled_sha256": backfilled_sha256,
        "retryable_errors": retryable_errors,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# Physically separated Production vs Shadow Ledgers (§3.2(3) item 1)
# ---------------------------------------------------------------------------


def mail_ingest_state_dir(data_root: Path) -> Path:
    return Path(data_root) / "state" / "mail-ingest"


def prod_ledger_path(data_root: Path) -> Path:
    return mail_ingest_state_dir(data_root) / "feishu_ledger.sqlite"


def shadow_ledger_path(data_root: Path) -> Path:
    return mail_ingest_state_dir(data_root) / "feishu_shadow_ledger.sqlite"


class FeishuLedger:
    """SQLite ledger for either production (``feishu_ledger.sqlite``) or shadow (``feishu_shadow_ledger.sqlite``)."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.db_path.parent, 0o700)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS feishu_ingested_messages (
                    mailbox_key TEXT NOT NULL,
                    feishu_message_id TEXT NOT NULL,
                    source_type TEXT NOT NULL DEFAULT '',
                    dedupe_key TEXT NOT NULL DEFAULT '',
                    rfc_message_id TEXT NOT NULL DEFAULT '',
                    internal_date_ms INTEGER NOT NULL DEFAULT 0,
                    body_sha256 TEXT NOT NULL DEFAULT '',
                    image_count INTEGER NOT NULL DEFAULT 0,
                    stage_mask INTEGER NOT NULL DEFAULT 0,
                    staged_payload_path TEXT,
                    status TEXT NOT NULL DEFAULT 'in_progress',
                    batch_id TEXT,
                    execution_id TEXT NOT NULL DEFAULT '',
                    bound_provider_account_id TEXT NOT NULL DEFAULT '',
                    bound_auth_epoch INTEGER NOT NULL DEFAULT 0,
                    committed_at TEXT,
                    PRIMARY KEY (mailbox_key, feishu_message_id)
                );
                CREATE INDEX IF NOT EXISTS idx_feishu_ingested_status
                    ON feishu_ingested_messages(mailbox_key, status);
                CREATE INDEX IF NOT EXISTS idx_feishu_ingested_dedupe
                    ON feishu_ingested_messages(dedupe_key);

                CREATE TABLE IF NOT EXISTS feishu_folder_cursors (
                    mailbox_key TEXT NOT NULL,
                    folder_id TEXT NOT NULL,
                    watermark_internal_date_ms INTEGER NOT NULL,
                    top_resume_page_token TEXT,
                    top_target_floor_ms INTEGER,
                    backfill_page_token TEXT,
                    backfill_target_floor_ms INTEGER,
                    candidate_new_watermark_ms INTEGER,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (mailbox_key, folder_id)
                );
                """
            )
            msg_cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(feishu_ingested_messages)").fetchall()
            }
            if "execution_id" not in msg_cols:
                conn.execute(
                    "ALTER TABLE feishu_ingested_messages ADD COLUMN execution_id TEXT NOT NULL DEFAULT ''"
                )
            if "bound_provider_account_id" not in msg_cols:
                conn.execute(
                    "ALTER TABLE feishu_ingested_messages ADD COLUMN bound_provider_account_id TEXT NOT NULL DEFAULT ''"
                )
            if "bound_auth_epoch" not in msg_cols:
                conn.execute(
                    "ALTER TABLE feishu_ingested_messages ADD COLUMN bound_auth_epoch INTEGER NOT NULL DEFAULT 0"
                )
            cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(feishu_folder_cursors)").fetchall()
            }
            if "top_target_floor_ms" not in cols:
                conn.execute("ALTER TABLE feishu_folder_cursors ADD COLUMN top_target_floor_ms INTEGER")
            conn.commit()
        if self.db_path.exists():
            os.chmod(self.db_path, 0o600)

    def get_cursor(self, mailbox_key: str, folder_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM feishu_folder_cursors WHERE mailbox_key = ? AND folder_id = ?",
                (mailbox_key, folder_id),
            ).fetchone()
            return dict(row) if row is not None else None

    def upsert_cursor(
        self,
        mailbox_key: str,
        folder_id: str,
        *,
        watermark_internal_date_ms: int,
        top_resume_page_token: str | None = None,
        top_target_floor_ms: int | None = None,
        backfill_page_token: str | None = None,
        backfill_target_floor_ms: int | None = None,
        candidate_new_watermark_ms: int | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO feishu_folder_cursors (
                    mailbox_key, folder_id, watermark_internal_date_ms,
                    top_resume_page_token, top_target_floor_ms, backfill_page_token,
                    backfill_target_floor_ms, candidate_new_watermark_ms, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(mailbox_key, folder_id) DO UPDATE SET
                    watermark_internal_date_ms = excluded.watermark_internal_date_ms,
                    top_resume_page_token = excluded.top_resume_page_token,
                    top_target_floor_ms = excluded.top_target_floor_ms,
                    backfill_page_token = excluded.backfill_page_token,
                    backfill_target_floor_ms = excluded.backfill_target_floor_ms,
                    candidate_new_watermark_ms = excluded.candidate_new_watermark_ms,
                    updated_at = excluded.updated_at
                """,
                (
                    mailbox_key,
                    folder_id,
                    int(watermark_internal_date_ms),
                    top_resume_page_token,
                    int(top_target_floor_ms) if top_target_floor_ms is not None else None,
                    backfill_page_token,
                    int(backfill_target_floor_ms) if backfill_target_floor_ms is not None else None,
                    int(candidate_new_watermark_ms) if candidate_new_watermark_ms is not None else None,
                    now,
                ),
            )
            conn.commit()
        return {
            "mailbox_key": mailbox_key,
            "folder_id": folder_id,
            "watermark_internal_date_ms": int(watermark_internal_date_ms),
            "top_resume_page_token": top_resume_page_token,
            "top_target_floor_ms": top_target_floor_ms,
            "backfill_page_token": backfill_page_token,
            "backfill_target_floor_ms": backfill_target_floor_ms,
            "candidate_new_watermark_ms": candidate_new_watermark_ms,
            "updated_at": now,
        }

    def get_message(self, mailbox_key: str, feishu_message_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM feishu_ingested_messages WHERE mailbox_key = ? AND feishu_message_id = ?",
                (mailbox_key, feishu_message_id),
            ).fetchone()
            return dict(row) if row is not None else None

    def is_committed(self, mailbox_key: str, feishu_message_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT status FROM feishu_ingested_messages WHERE mailbox_key = ? AND feishu_message_id = ?",
                (mailbox_key, feishu_message_id),
            ).fetchone()
            return row is not None and row["status"] == "committed"

    def list_incomplete_messages(self, mailbox_key: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM feishu_ingested_messages
                WHERE mailbox_key = ? AND status IN ('in_progress', 'retryable_error')
                ORDER BY internal_date_ms ASC, feishu_message_id ASC
                """,
                (mailbox_key,),
            ).fetchall()
            return [dict(r) for r in rows]

    def upsert_message(
        self,
        *,
        mailbox_key: str,
        feishu_message_id: str,
        source_type: str,
        dedupe_key: str,
        rfc_message_id: str,
        internal_date_ms: int,
        body_sha256: str = "",
        image_count: int = 0,
        stage_mask: int = 0,
        staged_payload_path: str | None = None,
        status: str = "in_progress",
        batch_id: str | None = None,
        execution_id: str = "",
        bound_provider_account_id: str = "",
        bound_auth_epoch: int = 0,
        committed_at: str | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO feishu_ingested_messages (
                    mailbox_key, feishu_message_id, source_type, dedupe_key, rfc_message_id,
                    internal_date_ms, body_sha256, image_count, stage_mask,
                    staged_payload_path, status, batch_id, execution_id,
                    bound_provider_account_id, bound_auth_epoch, committed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(mailbox_key, feishu_message_id) DO UPDATE SET
                    source_type = excluded.source_type,
                    dedupe_key = excluded.dedupe_key,
                    rfc_message_id = excluded.rfc_message_id,
                    internal_date_ms = excluded.internal_date_ms,
                    body_sha256 = excluded.body_sha256,
                    image_count = excluded.image_count,
                    stage_mask = excluded.stage_mask,
                    staged_payload_path = excluded.staged_payload_path,
                    status = excluded.status,
                    batch_id = excluded.batch_id,
                    execution_id = excluded.execution_id,
                    bound_provider_account_id = excluded.bound_provider_account_id,
                    bound_auth_epoch = excluded.bound_auth_epoch,
                    committed_at = excluded.committed_at
                """,
                (
                    mailbox_key,
                    feishu_message_id,
                    source_type,
                    dedupe_key,
                    rfc_message_id,
                    int(internal_date_ms),
                    body_sha256,
                    int(image_count),
                    int(stage_mask),
                    staged_payload_path,
                    status,
                    batch_id,
                    str(execution_id or ""),
                    str(bound_provider_account_id or ""),
                    int(bound_auth_epoch or 0),
                    committed_at,
                ),
            )
            conn.commit()

    def update_stage_mask(self, mailbox_key: str, feishu_message_id: str, stage_mask: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE feishu_ingested_messages SET stage_mask = ? WHERE mailbox_key = ? AND feishu_message_id = ?",
                (int(stage_mask), mailbox_key, feishu_message_id),
            )
            conn.commit()

    def mark_rejected(
        self,
        mailbox_key: str,
        feishu_message_id: str,
        *,
        status: str = "epoch_mismatch_rejected",
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE feishu_ingested_messages
                SET status = ?, staged_payload_path = NULL
                WHERE mailbox_key = ? AND feishu_message_id = ?
                """,
                (str(status), mailbox_key, feishu_message_id),
            )
            conn.commit()

    def mark_committed(self, mailbox_key: str, feishu_message_id: str, *, stage_mask: int = STAGE_ALL) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE feishu_ingested_messages
                SET stage_mask = ?, status = 'committed', staged_payload_path = NULL, committed_at = ?
                WHERE mailbox_key = ? AND feishu_message_id = ?
                """,
                (int(stage_mask), utc_now_iso(), mailbox_key, feishu_message_id),
            )
            conn.commit()

    def earliest_unmerged_internal_date_ms(
        self,
        mailbox_key: str,
        *,
        existing_dedupe_keys: set[str],
    ) -> int | None:
        """Return earliest ``internal_date_ms`` recorded in this ledger not yet in production."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT dedupe_key, internal_date_ms
                FROM feishu_ingested_messages
                WHERE mailbox_key = ? AND internal_date_ms > 0 AND dedupe_key <> ''
                ORDER BY internal_date_ms ASC
                """,
                (mailbox_key,),
            ).fetchall()
        for row in rows:
            if str(row["dedupe_key"]) not in existing_dedupe_keys:
                return int(row["internal_date_ms"])
        return None


def load_latest_shadow_scan_state(
    data_root: Path,
    *,
    ingest_backend: str,
) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[str, set[str]]]:
    """Restore shadow pagination cursors & seen message IDs from the latest successfully
    written shadow compare report for ``ingest_backend``.

    Failed reports (``shadow_failed is True`` or ``failed_reads > 0``) and incomplete
    reports (``shift_succeeded is not True``) are ignored so a partial/failed scan or
    failed report write NEVER advances the next shift's starting cursor.
    """
    rep_dir = mail_ingest_state_dir(data_root) / "shadow_reports"
    if not rep_dir.is_dir():
        return {}, {}
    period_order = {"AM": 0, "PM": 1}
    best_key: tuple[str, int, str, str] | None = None
    best_state: Mapping[str, Any] | None = None
    target_backend = str(ingest_backend or "").strip()
    try:
        paths = sorted(rep_dir.glob("shadow_*.json"))
    except OSError:
        return {}, {}
    for p in paths:
        try:
            doc = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(doc, Mapping):
            continue
        if target_backend and str(doc.get("ingest_backend") or "").strip() != target_backend:
            continue
        if doc.get("shift_succeeded") is not True:
            continue
        if doc.get("shadow_failed") is True or int(doc.get("failed_reads") or 0) > 0:
            continue
        state = doc.get("shadow_scan_state")
        if not isinstance(state, Mapping):
            continue
        d_str = str(doc.get("date") or "").strip()
        per = str(doc.get("period") or "").strip().upper()
        gen_at = str(doc.get("generated_at") or "").strip()
        rank = (d_str, period_order.get(per, -1), gen_at, p.name)
        if best_key is None or rank > best_key:
            best_key = rank
            best_state = state

    if best_state is None:
        return {}, {}

    cursors: dict[tuple[str, str], dict[str, Any]] = {}
    raw_cursors = best_state.get("cursors")
    if isinstance(raw_cursors, Mapping):
        for _k, cur in raw_cursors.items():
            if not isinstance(cur, Mapping):
                continue
            mb = str(cur.get("mailbox_key") or "").strip()
            fid = str(cur.get("folder_id") or "").strip()
            if not mb or not fid:
                continue
            try:
                wm = int(cur["watermark_internal_date_ms"])
            except (KeyError, TypeError, ValueError):
                continue
            cursors[(mb, fid)] = {
                "mailbox_key": mb,
                "folder_id": fid,
                "watermark_internal_date_ms": wm,
                "top_resume_page_token": cur.get("top_resume_page_token") or None,
                "top_target_floor_ms": (
                    int(cur["top_target_floor_ms"])
                    if cur.get("top_target_floor_ms") is not None
                    else None
                ),
                "backfill_page_token": cur.get("backfill_page_token") or None,
                "backfill_target_floor_ms": (
                    int(cur["backfill_target_floor_ms"])
                    if cur.get("backfill_target_floor_ms") is not None
                    else None
                ),
                "candidate_new_watermark_ms": (
                    int(cur["candidate_new_watermark_ms"])
                    if cur.get("candidate_new_watermark_ms") is not None
                    else None
                ),
                "updated_at": str(cur.get("updated_at") or ""),
            }

    committed_ids: dict[str, set[str]] = {}
    raw_committed = best_state.get("committed_ids")
    if isinstance(raw_committed, Mapping):
        for mb, ids in raw_committed.items():
            mb_s = str(mb or "").strip()
            if mb_s and isinstance(ids, list):
                committed_ids[mb_s] = {str(x).strip() for x in ids if str(x).strip()}
    return cursors, committed_ids


class InMemoryShadowLedger:
    """In-memory shadow scan ledger (zero SQLite writes).

    Holds per-shift shadow messages and pagination cursors strictly in memory so a
    mid-scan failure, timeout, epoch revocation, or report write failure NEVER mutates
    on-disk state. Cross-shift pagination progress is serialized into the shadow compare
    report via ``export_state()`` and restored ONLY from successfully written reports via
    ``from_latest_report()``.
    """

    def __init__(
        self,
        *,
        cursors: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
        committed_ids: Mapping[str, set[str]] | None = None,
    ) -> None:
        self._cursors: dict[tuple[str, str], dict[str, Any]] = {
            (str(k[0]), str(k[1])): dict(v) for k, v in (cursors or {}).items()
        }
        self._committed_ids: dict[str, set[str]] = {
            str(mb): set(ids) for mb, ids in (committed_ids or {}).items()
        }
        self._messages: dict[tuple[str, str], dict[str, Any]] = {}

    @classmethod
    def from_latest_report(
        cls,
        data_root: Path,
        *,
        ingest_backend: str,
    ) -> InMemoryShadowLedger:
        cursors, committed_ids = load_latest_shadow_scan_state(
            data_root, ingest_backend=ingest_backend
        )
        return cls(cursors=cursors, committed_ids=committed_ids)

    def get_cursor(self, mailbox_key: str, folder_id: str) -> dict[str, Any] | None:
        cur = self._cursors.get((mailbox_key, folder_id))
        return dict(cur) if cur is not None else None

    def upsert_cursor(
        self,
        mailbox_key: str,
        folder_id: str,
        *,
        watermark_internal_date_ms: int,
        top_resume_page_token: str | None = None,
        top_target_floor_ms: int | None = None,
        backfill_page_token: str | None = None,
        backfill_target_floor_ms: int | None = None,
        candidate_new_watermark_ms: int | None = None,
    ) -> dict[str, Any]:
        rec = {
            "mailbox_key": mailbox_key,
            "folder_id": folder_id,
            "watermark_internal_date_ms": int(watermark_internal_date_ms),
            "top_resume_page_token": top_resume_page_token,
            "top_target_floor_ms": int(top_target_floor_ms) if top_target_floor_ms is not None else None,
            "backfill_page_token": backfill_page_token,
            "backfill_target_floor_ms": (
                int(backfill_target_floor_ms) if backfill_target_floor_ms is not None else None
            ),
            "candidate_new_watermark_ms": (
                int(candidate_new_watermark_ms) if candidate_new_watermark_ms is not None else None
            ),
            "updated_at": utc_now_iso(),
        }
        self._cursors[(mailbox_key, folder_id)] = rec
        return dict(rec)

    def is_committed(self, mailbox_key: str, feishu_message_id: str) -> bool:
        return feishu_message_id in self._committed_ids.get(mailbox_key, set())

    def upsert_message(
        self,
        *,
        mailbox_key: str,
        feishu_message_id: str,
        source_type: str,
        dedupe_key: str,
        rfc_message_id: str = "",
        internal_date_ms: int = 0,
        body_sha256: str = "",
        image_count: int = 0,
        stage_mask: int = 0,
        status: str = "shadow_recorded",
        batch_id: str = "",
        committed_at: str = "",
        **_extra: Any,
    ) -> None:
        self._messages[(mailbox_key, feishu_message_id)] = {
            "mailbox_key": mailbox_key,
            "feishu_message_id": feishu_message_id,
            "source_type": source_type,
            "dedupe_key": dedupe_key,
            "rfc_message_id": rfc_message_id,
            "internal_date_ms": int(internal_date_ms),
            "body_sha256": body_sha256,
            "image_count": int(image_count),
            "stage_mask": int(stage_mask),
            "status": status,
            "batch_id": batch_id,
            "committed_at": committed_at,
        }
        self._committed_ids.setdefault(mailbox_key, set()).add(feishu_message_id)

    def export_state(self) -> dict[str, Any]:
        return {
            "cursors": {
                f"{mb}:{fid}": dict(cur)
                for (mb, fid), cur in sorted(self._cursors.items())
            },
            "committed_ids": {
                mb: sorted(ids)[-2000:]
                for mb, ids in sorted(self._committed_ids.items())
            },
        }


def _iso_or_date_to_ms(raw: Any) -> int | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        if len(text) == 10 and text[4] == "-" and text[7] == "-":
            dt = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        else:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return None


def compute_initial_production_watermark_ms(
    data_root: Path,
    vec_conn: sqlite3.Connection,
    mailbox_key: str,
    *,
    now_ms: int | None = None,
) -> int:
    """Compute initial production watermark via the Min-of-3 rule (§3.2(3), §7.4, §7.6).

    ``MIN(
        last_verified_prod_batch_start_ms - 48h,
        earliest_unmerged_shadow_feishu_only_internal_date_ms - 1h,   # when any exist
        cutover_now_ms - 48h,
    )``
    """
    ref_now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    candidates: list[int] = [ref_now_ms - OVERLAP_48H_MS]

    # 1. Last verified production output timestamp from vectors.db and state/funda-ai/index.sqlite
    prod_timestamps: list[int] = []
    try:
        row = vec_conn.execute(
            "SELECT MAX(created_at), MAX(date) FROM email_chunks"
        ).fetchone()
        if row is not None:
            ts = _iso_or_date_to_ms(row[0]) or _iso_or_date_to_ms(row[1])
            if ts is not None:
                prod_timestamps.append(ts)
    except sqlite3.Error:
        pass

    funda_db = Path(data_root) / "state" / "funda-ai" / "index.sqlite"
    if funda_db.is_file():
        try:
            with sqlite3.connect(str(funda_db), timeout=15) as fconn:
                row = fconn.execute(
                    "SELECT MAX(created_at), MAX(published_at) FROM documents"
                ).fetchone()
                if row is not None:
                    ts = _iso_or_date_to_ms(row[0]) or _iso_or_date_to_ms(row[1])
                    if ts is not None:
                        prod_timestamps.append(ts)
        except sqlite3.Error:
            pass

    if prod_timestamps:
        candidates.append(max(prod_timestamps) - OVERLAP_48H_MS)

    # 2. Earliest unmerged Feishu-only message from feishu_shadow_ledger.sqlite or shadow_reports
    shadow_db = shadow_ledger_path(data_root)
    rep_dir = mail_ingest_state_dir(data_root) / "shadow_reports"
    has_rep_dir = rep_dir.is_dir()
    if shadow_db.is_file() or has_rep_dir:
        ensure_dedupe_table(vec_conn)
        existing_keys = {
            str(r[0])
            for r in vec_conn.execute("SELECT dedupe_key FROM ingested_mail_dedupe").fetchall()
            if r[0]
        }
        if funda_db.is_file():
            try:
                with sqlite3.connect(str(funda_db), timeout=15) as fconn:
                    for (alias_key,) in fconn.execute("SELECT key FROM aliases").fetchall():
                        ak = str(alias_key or "")
                        if ak.startswith("message:"):
                            norm = normalize_rfc_message_id(ak[len("message:"):])
                            if norm:
                                existing_keys.add(f"rfc:{norm}")
                        elif ak.startswith("body:"):
                            existing_keys.add(f"sha256:{ak[len('body:'):]}")
            except sqlite3.Error:
                pass
        if shadow_db.is_file():
            shadow_ledger = FeishuLedger(shadow_db)
            earliest_shadow = shadow_ledger.earliest_unmerged_internal_date_ms(
                mailbox_key,
                existing_dedupe_keys=existing_keys,
            )
            if earliest_shadow is not None:
                candidates.append(earliest_shadow - SHADOW_ONLY_LOOKBACK_1H_MS)
        if has_rep_dir:
            earliest_rep_ms: int | None = None
            try:
                rep_paths = sorted(rep_dir.glob("shadow_*.json"))
            except OSError:
                rep_paths = []
            for rp in rep_paths:
                try:
                    rdoc = json.loads(rp.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if not isinstance(rdoc, Mapping) or rdoc.get("shift_succeeded") is not True:
                    continue
                for item in rdoc.get("feishu_only_messages") or ():
                    if not isinstance(item, Mapping):
                        continue
                    if str(item.get("mailbox_key") or "").strip() != mailbox_key:
                        continue
                    dkey = str(item.get("dedupe_key") or "").strip()
                    if not dkey or dkey in existing_keys:
                        continue
                    ts_ms = int(item.get("internal_date_ms") or 0)
                    if ts_ms > 0 and (earliest_rep_ms is None or ts_ms < earliest_rep_ms):
                        earliest_rep_ms = ts_ms
            if earliest_rep_ms is not None:
                candidates.append(earliest_rep_ms - SHADOW_ONLY_LOOKBACK_1H_MS)

    return max(0, min(candidates))


# ---------------------------------------------------------------------------
# UDS Proxy Client wrapper for market_digest_cli.py
# ---------------------------------------------------------------------------


class FeishuMailProxyClient:
    """Thin client talking to the parent's 0600 UDS read-only proxy."""

    def __init__(self, descriptor: Mapping[str, Any]) -> None:
        self.descriptor = dict(descriptor)
        self.execution_id = str(descriptor.get("execution_id") or "").strip()
        self.socket_path = str(descriptor.get("uds_socket_path") or "").strip()
        self.session_secret = str(descriptor.get("session_secret") or "").strip()
        self.ingest_backend = str(descriptor.get("ingest_backend") or "").strip()
        self.mode = str(descriptor.get("mode") or "").strip()
        self.run_mode = str(descriptor.get("run_mode") or "").strip()
        self.production_source = str(descriptor.get("production_source") or "").strip()
        raw_shadow = descriptor.get("shadow_source")
        self.shadow_source = (
            str(raw_shadow).strip() if isinstance(raw_shadow, str) and raw_shadow.strip() else None
        )
        self.has_user_mailbox = bool(descriptor.get("has_user_mailbox"))
        self.has_public_mailbox = bool(descriptor.get("has_public_mailbox"))
        try:
            self.bound_auth_epoch = int(descriptor.get("bound_auth_epoch") or 0)
        except (TypeError, ValueError):
            self.bound_auth_epoch = 0
        self.bound_provider_account_id = str(descriptor.get("bound_provider_account_id") or "").strip()
        self._deadline_monotonic: float | None = None

    def call(
        self,
        *,
        action: str,
        mailbox: str = "",
        params: Mapping[str, Any] | None = None,
        timeout: float = 35.0,
    ) -> dict[str, Any]:
        effective_timeout = float(timeout)
        deadline = getattr(self, "_deadline_monotonic", None)
        if deadline is not None:
            remaining = float(deadline) - time.monotonic()
            if remaining <= 0.0:
                raise ShadowScanTimeoutError("shadow_scan_timeout")
            effective_timeout = min(effective_timeout, remaining)
        req = {
            "session_secret": self.session_secret,
            "action": action,
            "mailbox": mailbox,
            "params": dict(params) if params is not None else {},
        }
        raw_req = (json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(effective_timeout)
        try:
            sock.connect(self.socket_path)
            sock.sendall(raw_req)
            buf = bytearray()
            while True:
                if deadline is not None:
                    rem = float(deadline) - time.monotonic()
                    if rem <= 0.0:
                        raise ShadowScanTimeoutError("shadow_scan_timeout")
                    sock.settimeout(min(effective_timeout, rem))
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf.extend(chunk)
                if b"\n" in chunk:
                    break
        except TimeoutError as exc:
            if deadline is not None and time.monotonic() >= float(deadline):
                raise ShadowScanTimeoutError("shadow_scan_timeout") from exc
            raise
        finally:
            sock.close()
        raw_line = bytes(buf).split(b"\n", 1)[0]
        resp = json.loads(raw_line.decode("utf-8"))
        if not isinstance(resp, dict):
            raise RuntimeError("Invalid UDS proxy response")
        if resp.get("code") == "integration_epoch_revoked":
            raise EpochRevokedError("integration_epoch_revoked")
        return resp

    def check_epoch(self) -> None:
        if not self.has_user_mailbox:
            return
        resp = self.call(action="check_epoch")
        if resp.get("ok") is not True:
            if resp.get("code") == "integration_epoch_revoked":
                raise EpochRevokedError("integration_epoch_revoked")
            raise ProxyCallError.from_response("check_epoch", resp, default_code="epoch_check_failed")

    def list_folders(self, mailbox: str) -> list[dict[str, Any]]:
        resp = self.call(action="list_folders", mailbox=mailbox)
        if resp.get("ok") is not True:
            raise ProxyCallError.from_response("list_folders", resp, default_code="list_folders_failed")
        items = (resp.get("data") or {}).get("items") or []
        return [i for i in items if isinstance(i, dict)]

    def list_messages(
        self,
        mailbox: str,
        *,
        folder_id: str = "INBOX",
        page_size: int = 20,
        page_token: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"folder_id": folder_id, "page_size": page_size}
        if page_token:
            params["page_token"] = page_token
        resp = self.call(action="list_messages", mailbox=mailbox, params=params)
        if resp.get("ok") is not True:
            fcode = resp.get("feishu_code")
            if fcode in _EXPIRED_PAGE_TOKEN_CODES:
                return {"_expired_page_token": True, "items": [], "has_more": False}
            raise ProxyCallError.from_response("list_messages", resp, default_code="list_messages_failed")
        return dict(resp.get("data") or {})

    def get_message(self, mailbox: str, message_id: str) -> dict[str, Any]:
        resp = self.call(
            action="get_message",
            mailbox=mailbox,
            params={"message_id": message_id},
        )
        if resp.get("ok") is not True:
            raise RetryableMessageError(f"get_message failed ({resp.get('code')})")
        data = resp.get("data") or {}
        if isinstance(data.get("message"), dict):
            return dict(data["message"])
        return dict(data)


# ---------------------------------------------------------------------------
# Lossless raw (.eml) parsing & mail classification (§3.2(3) item 3)
# ---------------------------------------------------------------------------


def _decode_b64url(raw_b64url: str) -> bytes:
    cleaned = "".join(str(raw_b64url or "").split())
    if not cleaned:
        return b""
    pad = "=" * ((-len(cleaned)) % 4)
    return base64.urlsafe_b64decode((cleaned + pad).encode("ascii"))


def _parse_internal_date_ms(raw: Any) -> int | None:
    if raw is None or raw == "":
        return None
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if val <= 0:
        return None
    return val * 1000 if val < 10_000_000_000 else val


def _decode_mime_header(value: str) -> str:
    if not value:
        return ""
    try:
        parts = decode_header(value)
        out: list[str] = []
        for part, enc in parts:
            if isinstance(part, bytes):
                out.append(part.decode(enc or "utf-8", errors="replace"))
            else:
                out.append(str(part))
        return "".join(out)
    except Exception:
        return str(value)


def _extract_body_from_mime_payload(payload: Mapping[str, Any]) -> str:
    def _find(node: Mapping[str, Any], target_mime: str) -> str:
        if node.get("mimeType") == target_mime:
            data = (node.get("body") or {}).get("data")
            if data:
                return _decode_b64url(str(data)).decode("utf-8", errors="replace")
        for child in node.get("parts") or []:
            if isinstance(child, Mapping):
                found = _find(child, target_mime)
                if found:
                    return found
        return ""

    plain = _find(payload, "text/plain")
    if plain.strip():
        return plain
    html_part = _find(payload, "text/html")
    if html_part.strip():
        return html_to_text_canonical(html_part)
    return ""


def parse_feishu_raw_message(
    detail: Mapping[str, Any],
    *,
    mailbox_key: str,
    feishu_message_id: str,
    mime_payload_fn: Callable[[Any], dict[str, Any]],
) -> dict[str, Any]:
    """Reconstruct lossless ``mail`` dict + ``_mime_payload`` from Feishu message detail ``raw``."""
    internal_date_ms = _parse_internal_date_ms(detail.get("internal_date"))
    if internal_date_ms is None:
        raise RetryableMessageError("missing_internal_date")

    raw_b64 = detail.get("raw")
    if not isinstance(raw_b64, str) or not raw_b64.strip():
        raise RetryableMessageError("missing_raw_eml")
    try:
        eml_bytes = _decode_b64url(raw_b64)
    except Exception as exc:
        raise RetryableMessageError("invalid_raw_base64url") from exc
    if not eml_bytes:
        raise RetryableMessageError("empty_raw_eml")

    try:
        msg = BytesParser(policy=policy.default).parsebytes(eml_bytes)
        mime_tree = mime_payload_fn(msg)
    except Exception as exc:
        raise RetryableMessageError("eml_parse_failed") from exc

    mime_wrapper = {
        "id": f"feishu:{mailbox_key}:{feishu_message_id}",
        "internalDate": str(internal_date_ms),
        "payload": mime_tree,
    }
    headers = {
        str(h.get("name") or "").lower(): str(h.get("value") or "")
        for h in mime_tree.get("headers") or []
        if isinstance(h, Mapping)
    }

    from_addr = _decode_mime_header(headers.get("from", ""))
    subject = _decode_mime_header(headers.get("subject", ""))
    date_header = headers.get("date", "").strip()
    # Ensure RFC Date header has a timezone (funda_ai requires timezone-aware Date);
    # preserve genuine RFC Date whenever valid, fall back to UTC internal_date_ms otherwise.
    valid_date = False
    if date_header:
        try:
            dt = email_utils.parsedate_to_datetime(date_header)
            if dt is not None and dt.tzinfo is not None:
                valid_date = True
        except Exception:
            valid_date = False
    if not valid_date:
        date_header = email_utils.format_datetime(
            datetime.fromtimestamp(internal_date_ms / 1000.0, tz=timezone.utc)
        )

    body = _extract_body_from_mime_payload(mime_tree)
    if not body.strip():
        raise RetryableMessageError("empty_body")

    rfc_mid_raw = headers.get("message-id", "").strip()
    dedupe_key, norm_rfc, body_sha = compute_mail_dedupe_key(rfc_mid_raw, body)

    raw_atts = detail.get("attachments")
    attachments: list[dict[str, Any]] = []
    if isinstance(raw_atts, list):
        for att in raw_atts:
            if isinstance(att, Mapping):
                attachments.append(
                    {
                        "id": str(att.get("id") or att.get("attachment_id") or ""),
                        "filename": str(att.get("filename") or ""),
                        "cid": str(att.get("cid") or ""),
                        "mime_type": str(att.get("mime_type") or ""),
                        "is_inline": bool(att.get("is_inline", False)),
                    }
                )

    return {
        "id": f"feishu:{mailbox_key}:{feishu_message_id}",
        "from": from_addr,
        "subject": subject,
        "date": date_header,
        "body": body,
        "rfc_message_id": norm_rfc,
        "dedupe_key": dedupe_key,
        "body_sha256": body_sha,
        "internal_date_ms": internal_date_ms,
        "_mime_payload": mime_wrapper,
        "_raw_eml_bytes": eml_bytes,
        "_feishu_mailbox_key": mailbox_key,
        "_feishu_message_id": feishu_message_id,
        "_feishu_attachments": attachments,
        "_x_original_from": headers.get("x-original-from", ""),
        "_reply_to": headers.get("reply-to", ""),
    }


_DOMAIN_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def _normalize_whitelist_domain(raw: object) -> str | None:
    dom = str(raw or "").strip().lower()
    if dom.startswith("@"):
        dom = dom[1:].strip()
    dom = dom.rstrip(".")
    if not dom or dom.startswith(".") or "@" in dom or any(ch.isspace() for ch in dom):
        return None
    labels = dom.split(".")
    if any(not _DOMAIN_LABEL_RE.fullmatch(lbl) for lbl in labels):
        return None
    return dom


def _extract_header_email_domains(header_values: Sequence[str]) -> list[str]:
    out: list[str] = []
    non_empty = [v for v in header_values if isinstance(v, str) and v.strip()]
    if not non_empty:
        return out
    for _display, addr in email_utils.getaddresses(non_empty):
        cleaned = str(addr or "").strip().lower()
        if cleaned.count("@") != 1:
            continue
        local, host = cleaned.split("@", 1)
        if not local or any(ch.isspace() for ch in local):
            continue
        host = host.rstrip(".")
        if not host or host.startswith(".") or any(ch.isspace() for ch in host):
            continue
        labels = host.split(".")
        if any(not _DOMAIN_LABEL_RE.fullmatch(lbl) for lbl in labels):
            continue
        out.append(host)
    return out


def matches_sales_domains(mail: Mapping[str, Any], domains: Sequence[str]) -> bool:
    """Match sell-side whitelist domains across ``From``, ``X-Original-From``, and ``Reply-To`` (§3.2(3)).

    Parses RFC 5322 email addresses from the three headers and enforces exact domain-boundary
    matching (``@example.com`` or subdomain ``@sub.example.com``; never substring matching).
    Returns ``False`` when the configured whitelist is empty.
    """
    normalized_domains: list[str] = []
    for d in domains:
        norm = _normalize_whitelist_domain(d)
        if norm is not None:
            normalized_domains.append(norm)
    if not normalized_domains:
        return False
    header_values = [
        str(mail.get("from") or ""),
        str(mail.get("_x_original_from") or ""),
        str(mail.get("_reply_to") or ""),
    ]
    addr_domains = _extract_header_email_domains(header_values)
    if not addr_domains:
        return False
    for host in addr_domains:
        for dom in normalized_domains:
            if host == dom or host.endswith("." + dom):
                return True
    return False


def classify_feishu_mail(
    mail: Mapping[str, Any],
    *,
    mailbox_key: str,
    domains: Sequence[str],
    is_funda_fn: Callable[[Mapping[str, Any]], bool],
) -> str | None:
    """Return ``'funda-ai'``, ``'sales-notes'``, or ``None`` (ignore non-matching mail)."""
    if is_funda_fn(mail):
        return "funda-ai"
    if mailbox_key == "user":
        return "sales-notes" if matches_sales_domains(mail, domains) else None
    # Public mailbox: accept funda-ai (handled above) or configured research domains if forwarded
    if matches_sales_domains(mail, domains):
        return "sales-notes"
    return None


# ---------------------------------------------------------------------------
# Two-Segment Independent Page-Budget Resumable Scan (§3.2(3) item 1, §7.6)
# ---------------------------------------------------------------------------


def _extract_list_items(
    page: Mapping[str, Any],
) -> tuple[list[str], str | None, bool, bool]:
    """Parse a Feishu list_messages page non-strictly.

    Returns ``(msg_ids, next_token, has_more, pagination_incomplete)``:
    - An empty/non-mapping response cannot prove the scan completed.
    - Claiming ``has_more=True`` without a usable continuation token leaves the scan incomplete.
    """
    if not isinstance(page, Mapping) or not page:
        return [], None, False, True
    raw_items = page.get("items") or []
    msg_ids: list[str] = []
    if isinstance(raw_items, (list, tuple)):
        for item in raw_items:
            if isinstance(item, str) and item.strip():
                msg_ids.append(item.strip())
            elif isinstance(item, Mapping):
                mid = str(item.get("message_id") or item.get("id") or "").strip()
                if mid:
                    msg_ids.append(mid)
    next_token = str(page.get("page_token") or "").strip() or None
    claimed_more = bool(page.get("has_more"))
    missing_token = claimed_more and not next_token
    has_more = claimed_more and bool(next_token)
    return msg_ids, next_token, has_more, missing_token


def scan_mailbox_folder(
    *,
    proxy: FeishuMailProxyClient,
    ledger: FeishuLedger,
    mailbox_key: str,
    folder_id: str,
    initial_watermark_ms: int,
    initial_floor_ms: int | None = None,
    should_continue_past_floor: Callable[[], bool] | None = None,
    stateless_cursors: bool = False,
    max_top_pages: int = DEFAULT_MAX_TOP_PAGES,
    max_backfill_pages: int = DEFAULT_MAX_BACKFILL_PAGES,
    on_message_id: Callable[[str], int | None],
    deadline_monotonic: float | None = None,
    max_expired_token_retries: int = DEFAULT_MAX_EXPIRED_PAGE_TOKEN_RETRIES,
) -> dict[str, Any]:
    """Run Segment 1 (top new mail) and Segment 2 (deep backfill) with independent page budgets.

    ``on_message_id(feishu_message_id)`` processes one message and returns its authoritative
    ``internal_date_ms`` (or ``None`` if fetch failed/retryable).
    When ``deadline_monotonic`` is set, every list page, expired page-token retry, and message
    callback counts against the overall deadline and raises ``ShadowScanTimeoutError`` on expiry.
    When ``stateless_cursors`` is ``True`` (shadow paths), scans always cold-start from
    ``initial_floor_ms`` (or ``initial_watermark_ms - OVERLAP_48H_MS``) without reading or
    writing top/backfill cursors in ``ledger``.
    When ``should_continue_past_floor`` is provided and returns ``True`` after ``floor_ms`` is
    crossed, scanning continues past ``floor_ms`` (within existing page & deadline budgets) until
    it returns ``False`` or pages run out.
    """
    expired_token_limit = max(1, int(max_expired_token_retries))
    top_pages_used = 0
    backfill_pages_used = 0
    listed_count = 0
    more_unfetched = False
    needs_fresh_page1_sweep = False
    seen_ids: set[str] = set()
    seen_ts: dict[str, int] = {}

    def _timeout_progress() -> dict[str, Any]:
        return {
            "mailbox_key": mailbox_key,
            "folder_id": folder_id,
            "top_pages": top_pages_used,
            "backfill_pages": backfill_pages_used,
            "pages": top_pages_used + backfill_pages_used,
            "listed": listed_count,
            "more_unfetched": True,
        }

    def _check_deadline() -> None:
        if deadline_monotonic is not None and time.monotonic() >= float(deadline_monotonic):
            raise ShadowScanTimeoutError("shadow_scan_timeout", progress=_timeout_progress())

    def _list_page(tok: str | None) -> dict[str, Any]:
        try:
            return proxy.list_messages(
                mailbox_key,
                folder_id=folder_id,
                page_size=20,
                page_token=tok,
            )
        except ShadowScanTimeoutError as exc:
            if exc.progress is None:
                exc.progress = _timeout_progress()
            raise

    def _handle_mid(mid: str) -> int | None:
        try:
            return on_message_id(mid)
        except ShadowScanTimeoutError as exc:
            if exc.progress is None:
                exc.progress = _timeout_progress()
            raise

    _check_deadline()
    cursor = None if stateless_cursors else ledger.get_cursor(mailbox_key, folder_id)
    has_restored_cursor = cursor is not None
    if cursor is None:
        watermark_ms = int(initial_watermark_ms)
        top_resume_tok: str | None = None
        top_floor_ms: int | None = None
        backfill_tok: str | None = None
        backfill_floor_ms: int | None = None
        candidate_wm_ms: int | None = None
    else:
        watermark_ms = int(cursor["watermark_internal_date_ms"])
        top_resume_tok = cursor.get("top_resume_page_token") or None
        top_floor_ms = (
            int(cursor["top_target_floor_ms"])
            if cursor.get("top_target_floor_ms") is not None
            else None
        )
        backfill_tok = cursor.get("backfill_page_token") or None
        backfill_floor_ms = (
            int(cursor["backfill_target_floor_ms"])
            if cursor.get("backfill_target_floor_ms") is not None
            else None
        )
        candidate_wm_ms = (
            int(cursor["candidate_new_watermark_ms"])
            if cursor.get("candidate_new_watermark_ms") is not None
            else None
        )

    case_a_reached_floor = False
    top_incomplete = False

    # ---- Segment 1: Top New Mail Scan (independent budget = max_top_pages) ----
    if backfill_tok is None and top_resume_tok is None and top_floor_ms is None:
        # Case A: Clean steady-state scan from page 1 down to floor_ms
        if not has_restored_cursor and initial_floor_ms is not None:
            floor_ms = int(initial_floor_ms)
        else:
            floor_ms = watermark_ms - OVERLAP_48H_MS
        page_tok: str | None = None
        reached_floor = False
        scan_done = False
        last_next_tok: str | None = None
        last_has_more = False
        expired_retries = 0

        while top_pages_used < max_top_pages:
            _check_deadline()
            page = _list_page(page_tok)
            _check_deadline()
            if isinstance(page, Mapping) and page.get("_expired_page_token"):
                expired_retries += 1
                if expired_retries > expired_token_limit:
                    raise ProxyCallError("expired_page_token_retries_exhausted")
                page_tok = None
                continue
            expired_retries = 0
            top_pages_used += 1
            msg_ids, next_tok, has_more, page_incomplete = _extract_list_items(page)
            last_next_tok = next_tok
            last_has_more = has_more

            for mid in msg_ids:
                _check_deadline()
                if mid in seen_ids:
                    continue
                seen_ids.add(mid)
                listed_count += 1
                msg_ts = _handle_mid(mid)
                _check_deadline()
                if msg_ts is not None:
                    if candidate_wm_ms is None or msg_ts > candidate_wm_ms:
                        candidate_wm_ms = msg_ts
                    if msg_ts < floor_ms:
                        reached_floor = True

            if page_incomplete:
                top_incomplete = True
                more_unfetched = True
                break
            need_more_for_match = (
                reached_floor
                and should_continue_past_floor is not None
                and bool(should_continue_past_floor())
            )
            if (reached_floor and not need_more_for_match) or not has_more:
                scan_done = True
                break
            page_tok = next_tok

        case_a_reached_floor = reached_floor
        if scan_done:
            if candidate_wm_ms is not None and candidate_wm_ms > watermark_ms:
                watermark_ms = candidate_wm_ms
            candidate_wm_ms = None
            top_resume_tok = None
            top_floor_ms = None
            if not stateless_cursors:
                ledger.upsert_cursor(
                    mailbox_key,
                    folder_id,
                    watermark_internal_date_ms=watermark_ms,
                    top_resume_page_token=None,
                    top_target_floor_ms=None,
                    backfill_page_token=None,
                    backfill_target_floor_ms=None,
                    candidate_new_watermark_ms=None,
                )
        else:
            # Exhausted max_top_pages before completing scan -> initialize deep backfill!
            backfill_tok = last_next_tok if last_has_more else None
            backfill_floor_ms = floor_ms if backfill_tok else None
            top_resume_tok = None
            top_floor_ms = None
            more_unfetched = more_unfetched or bool(backfill_tok)
            if not stateless_cursors:
                ledger.upsert_cursor(
                    mailbox_key,
                    folder_id,
                    watermark_internal_date_ms=watermark_ms,
                    top_resume_page_token=None,
                    top_target_floor_ms=None,
                    backfill_page_token=backfill_tok,
                    backfill_target_floor_ms=backfill_floor_ms,
                    candidate_new_watermark_ms=candidate_wm_ms,
                )
    else:
        # Case B: Active deep backfill cursor OR unfinished top-resume debt exists.
        # Persist & preserve a FIXED junction lower bound (`top_target_floor_ms`) for the
        # active top wave until that lower bound is actually reached; never replace it with
        # a higher timestamp from an incomplete sweep.
        started_from_resume = top_resume_tok is not None
        if top_floor_ms is None:
            junction_base = candidate_wm_ms if candidate_wm_ms is not None else watermark_ms
            top_floor_ms = junction_base - TOP_JUNCTION_OVERLAP_10M_MS
        page_tok = top_resume_tok
        sweeping_from_page_one = page_tok is None
        top_reached_junction = False
        wave_top_max = candidate_wm_ms
        last_next_tok = None
        last_has_more = False
        expired_retries = 0

        while top_pages_used < max_top_pages:
            _check_deadline()
            page = _list_page(page_tok)
            _check_deadline()
            if isinstance(page, Mapping) and page.get("_expired_page_token"):
                expired_retries += 1
                if expired_retries > expired_token_limit:
                    raise ProxyCallError("expired_page_token_retries_exhausted")
                # Expired top cursor -> restart from page 1 with the SAME fixed top_floor_ms
                page_tok = None
                sweeping_from_page_one = True
                continue
            expired_retries = 0
            top_pages_used += 1
            msg_ids, next_tok, has_more, page_incomplete = _extract_list_items(page)
            last_next_tok = next_tok
            last_has_more = has_more

            for mid in msg_ids:
                _check_deadline()
                if mid in seen_ids:
                    known_ts = seen_ts.get(mid)
                    if known_ts is not None and known_ts < top_floor_ms:
                        top_reached_junction = True
                    continue
                seen_ids.add(mid)
                listed_count += 1
                msg_ts = _handle_mid(mid)
                _check_deadline()
                if msg_ts is not None:
                    seen_ts[mid] = msg_ts
                    # Only raise candidate ceiling from page-1 sweeps; resuming an older
                    # mid-wave cursor must not advance past unseen mail arriving above it.
                    if sweeping_from_page_one and (wave_top_max is None or msg_ts > wave_top_max):
                        wave_top_max = msg_ts
                    if msg_ts < top_floor_ms:
                        top_reached_junction = True

            if page_incomplete:
                top_incomplete = True
                more_unfetched = True
                break
            if top_reached_junction or not has_more:
                top_reached_junction = True
                break
            page_tok = next_tok

        candidate_wm_ms = wave_top_max
        if top_reached_junction:
            # Current top wave reached its fixed junction lower bound -> clear old top resume token.
            top_resume_tok = None
            top_floor_ms = None
            # If we started from an old mid-wave resume cursor (never touched page 1 yet), new mail
            # may have arrived at the top while resuming. Sweep from page 1 using any remaining top
            # budget regardless of whether deep backfill is still active; if no budget remains,
            # retain an explicit uncovered state (`needs_fresh_page1_sweep` + persisted
            # `top_target_floor_ms`) so even if deep backfill finishes in this same shift, coverage
            # is NOT reported complete until the page-1 sweep actually completes.
            if started_from_resume and not sweeping_from_page_one:
                covered_ceiling = max(
                    watermark_ms,
                    candidate_wm_ms if candidate_wm_ms is not None else watermark_ms,
                )
                fresh_floor_ms = covered_ceiling - TOP_JUNCTION_OVERLAP_10M_MS
                if top_pages_used < max_top_pages:
                    fresh_tok: str | None = None
                    fresh_reached = False
                    fresh_max = covered_ceiling
                    fresh_last_tok: str | None = None
                    fresh_has_more = False
                    fresh_expired_retries = 0
                    while top_pages_used < max_top_pages:
                        _check_deadline()
                        fpage = _list_page(fresh_tok)
                        _check_deadline()
                        if isinstance(fpage, Mapping) and fpage.get("_expired_page_token"):
                            fresh_expired_retries += 1
                            if fresh_expired_retries > expired_token_limit:
                                raise ProxyCallError("expired_page_token_retries_exhausted")
                            fresh_tok = None
                            continue
                        fresh_expired_retries = 0
                        top_pages_used += 1
                        f_ids, f_next, f_more, f_incomplete = _extract_list_items(fpage)
                        fresh_last_tok = f_next
                        fresh_has_more = f_more
                        for mid in f_ids:
                            _check_deadline()
                            if mid in seen_ids:
                                known_ts = seen_ts.get(mid)
                                if known_ts is not None:
                                    if known_ts > fresh_max:
                                        fresh_max = known_ts
                                    if known_ts < fresh_floor_ms:
                                        fresh_reached = True
                                continue
                            seen_ids.add(mid)
                            listed_count += 1
                            msg_ts = _handle_mid(mid)
                            _check_deadline()
                            if msg_ts is not None:
                                seen_ts[mid] = msg_ts
                                if msg_ts > fresh_max:
                                    fresh_max = msg_ts
                                if msg_ts < fresh_floor_ms:
                                    fresh_reached = True
                        if f_incomplete:
                            top_incomplete = True
                            more_unfetched = True
                            break
                        if fresh_reached or not f_more:
                            fresh_reached = True
                            break
                        fresh_tok = f_next
                    if fresh_reached:
                        if backfill_tok is None:
                            watermark_ms = max(watermark_ms, fresh_max)
                            candidate_wm_ms = None
                        else:
                            candidate_wm_ms = max(covered_ceiling, fresh_max)
                    else:
                        top_resume_tok = fresh_last_tok if fresh_has_more else None
                        top_floor_ms = fresh_floor_ms if top_resume_tok else None
                        candidate_wm_ms = fresh_max
                        more_unfetched = more_unfetched or bool(top_resume_tok)
                else:
                    # Zero top-page budget left to sweep from page 1 this shift:
                    # preserve uncovered state explicitly even if backfill also finishes this shift!
                    needs_fresh_page1_sweep = True
                    top_floor_ms = fresh_floor_ms
                    candidate_wm_ms = covered_ceiling
                    if backfill_tok is None:
                        watermark_ms = max(watermark_ms, covered_ceiling)
                    more_unfetched = True
            elif backfill_tok is None:
                if candidate_wm_ms is not None and candidate_wm_ms > watermark_ms:
                    watermark_ms = candidate_wm_ms
                candidate_wm_ms = None
        else:
            top_resume_tok = last_next_tok if last_has_more else None
            if top_resume_tok is None:
                top_floor_ms = None
            else:
                more_unfetched = True

        # Preserve backfill_tok & backfill_floor_ms untouched!
        ledger.upsert_cursor(
            mailbox_key,
            folder_id,
            watermark_internal_date_ms=watermark_ms,
            top_resume_page_token=top_resume_tok,
            top_target_floor_ms=top_floor_ms,
            backfill_page_token=backfill_tok,
            backfill_target_floor_ms=backfill_floor_ms,
            candidate_new_watermark_ms=candidate_wm_ms,
        )

    # ---- Segment 2: Deep Backfill Scan (independent budget = max_backfill_pages) ----
    if backfill_tok is not None:
        effective_floor = (
            backfill_floor_ms if backfill_floor_ms is not None else (watermark_ms - OVERLAP_48H_MS)
        )
        page_tok = backfill_tok
        bf_reached_floor = case_a_reached_floor
        bf_done = False
        fast_forward_mode = False
        bf_expired_retries = 0

        while backfill_pages_used < max_backfill_pages and page_tok is not None:
            _check_deadline()
            page = _list_page(
                None if (fast_forward_mode and page_tok == "__FAST_FORWARD_START__") else page_tok
            )
            _check_deadline()
            if isinstance(page, Mapping) and page.get("_expired_page_token"):
                bf_expired_retries += 1
                if bf_expired_retries > expired_token_limit:
                    raise ProxyCallError("expired_page_token_retries_exhausted")
                # Expired cursor -> fast-forward from page 1 skipping committed message IDs.
                # The rescan starts above the floor again, so re-detect it from the new pages.
                fast_forward_mode = True
                bf_reached_floor = False
                page_tok = "__FAST_FORWARD_START__"
                continue
            bf_expired_retries = 0
            backfill_pages_used += 1
            msg_ids, next_tok, has_more, page_incomplete = _extract_list_items(page)

            for mid in msg_ids:
                _check_deadline()
                if mid in seen_ids:
                    continue
                if fast_forward_mode and ledger.is_committed(mailbox_key, mid):
                    continue
                seen_ids.add(mid)
                listed_count += 1
                msg_ts = _handle_mid(mid)
                _check_deadline()
                if msg_ts is not None and msg_ts < effective_floor:
                    bf_reached_floor = True
                if (
                    not page_incomplete
                    and bf_reached_floor
                    and should_continue_past_floor is not None
                    and not bool(should_continue_past_floor())
                ):
                    bf_done = True
                    backfill_tok = None
                    break

            if page_incomplete:
                more_unfetched = True
                break
            if bf_done:
                break
            bf_need_more_for_match = (
                bf_reached_floor
                and should_continue_past_floor is not None
                and bool(should_continue_past_floor())
            )
            if (bf_reached_floor and not bf_need_more_for_match) or not has_more:
                bf_done = True
                backfill_tok = None
                break

            page_tok = next_tok
            backfill_tok = next_tok
            # Persist backfill cursor after each durably processed page
            if not stateless_cursors:
                ledger.upsert_cursor(
                    mailbox_key,
                    folder_id,
                    watermark_internal_date_ms=watermark_ms,
                    top_resume_page_token=top_resume_tok,
                    top_target_floor_ms=top_floor_ms,
                    backfill_page_token=backfill_tok,
                    backfill_target_floor_ms=effective_floor,
                    candidate_new_watermark_ms=candidate_wm_ms,
                )

        if bf_done:
            if top_resume_tok is None and not needs_fresh_page1_sweep:
                if candidate_wm_ms is not None and candidate_wm_ms > watermark_ms:
                    watermark_ms = candidate_wm_ms
                if not top_incomplete:
                    more_unfetched = False
                if not stateless_cursors:
                    ledger.upsert_cursor(
                        mailbox_key,
                        folder_id,
                        watermark_internal_date_ms=watermark_ms,
                        top_resume_page_token=None,
                        top_target_floor_ms=None,
                        backfill_page_token=None,
                        backfill_target_floor_ms=None,
                        candidate_new_watermark_ms=None,
                    )
            elif needs_fresh_page1_sweep:
                # Deep backfill finished in the same shift as an old mid-wave top resume,
                # but this shift never swept from page 1! Advance watermark ONLY to the covered
                # ceiling and persist `top_target_floor_ms` as uncovered state until page 1 runs.
                if candidate_wm_ms is not None and candidate_wm_ms > watermark_ms:
                    watermark_ms = candidate_wm_ms
                more_unfetched = True
                ledger.upsert_cursor(
                    mailbox_key,
                    folder_id,
                    watermark_internal_date_ms=watermark_ms,
                    top_resume_page_token=None,
                    top_target_floor_ms=top_floor_ms,
                    backfill_page_token=None,
                    backfill_target_floor_ms=None,
                    candidate_new_watermark_ms=candidate_wm_ms,
                )
            else:
                # Top resume still pending; clear backfill cursor and HOLD watermark & fixed
                # top_target_floor_ms until the uncovered top gap is closed.
                more_unfetched = True
                ledger.upsert_cursor(
                    mailbox_key,
                    folder_id,
                    watermark_internal_date_ms=watermark_ms,
                    top_resume_page_token=top_resume_tok,
                    top_target_floor_ms=top_floor_ms,
                    backfill_page_token=None,
                    backfill_target_floor_ms=None,
                    candidate_new_watermark_ms=candidate_wm_ms,
                )
        else:
            more_unfetched = True

    return {
        "mailbox_key": mailbox_key,
        "folder_id": folder_id,
        "top_pages": top_pages_used,
        "backfill_pages": backfill_pages_used,
        "pages": top_pages_used + backfill_pages_used,
        "listed": listed_count,
        "more_unfetched": more_unfetched,
        "cursor": None if stateless_cursors else ledger.get_cursor(mailbox_key, folder_id),
    }


# ---------------------------------------------------------------------------
# Staged payload persistence & 3-stage idempotent commit (§3.2(3) item 3)
# ---------------------------------------------------------------------------


def _staged_dir(data_root: Path) -> Path:
    d = mail_ingest_state_dir(data_root) / "staged"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)
    return d


def write_staged_payload(
    data_root: Path,
    mailbox_key: str,
    feishu_message_id: str,
    mail: Mapping[str, Any],
) -> str:
    """Persist staged message payload (0600, fsynced) tagged with mailbox."""
    key_hash = hashlib.sha256(f"{mailbox_key}\0{feishu_message_id}".encode("utf-8")).hexdigest()[:24]
    path = _staged_dir(data_root) / f"{key_hash}.json"
    serializable = {
        k: v
        for k, v in mail.items()
        if k != "_raw_eml_bytes"
    }
    raw_bytes = mail.get("_raw_eml_bytes")
    if isinstance(raw_bytes, (bytes, bytearray)):
        serializable["_raw_eml_b64"] = base64.b64encode(bytes(raw_bytes)).decode("ascii")
    serializable["_mailbox_key"] = str(mailbox_key or "").strip()
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(serializable, fh, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return str(path)


def load_staged_payload(path_str: str) -> dict[str, Any] | None:
    p = Path(path_str)
    if not p.is_file():
        return None
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return None
    b64 = data.pop("_raw_eml_b64", None)
    if isinstance(b64, str) and b64:
        data["_raw_eml_bytes"] = base64.b64decode(b64.encode("ascii"))
    return data


def remove_staged_payload(path_str: str | None) -> None:
    if not path_str:
        return
    try:
        Path(path_str).unlink(missing_ok=True)
    except OSError:
        pass


def _staged_artifacts_dir(data_root: Path, mailbox_key: str, feishu_message_id: str) -> Path:
    key_hash = hashlib.sha256(f"{mailbox_key}\0{feishu_message_id}".encode("utf-8")).hexdigest()[:24]
    base = mail_ingest_state_dir(data_root) / "staged_artifacts"
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(base, 0o700)
    d = base / key_hash
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)
    return d


def write_staged_artifact(
    data_root: Path,
    mailbox_key: str,
    feishu_message_id: str,
    name: str,
    payload: Mapping[str, Any],
) -> Path:
    """Persist one reader-invisible, replayable stage artifact (0600, fsynced)."""
    d = _staged_artifacts_dir(data_root, mailbox_key, feishu_message_id)
    path = d / f"{name}.json"
    data = dict(payload)
    data["mailbox_key"] = str(mailbox_key or "").strip()
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
    return path


def load_staged_artifact(
    data_root: Path,
    mailbox_key: str,
    feishu_message_id: str,
    name: str,
) -> dict[str, Any] | None:
    key_hash = hashlib.sha256(f"{mailbox_key}\0{feishu_message_id}".encode("utf-8")).hexdigest()[:24]
    path = mail_ingest_state_dir(data_root) / "staged_artifacts" / key_hash / f"{name}.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def remove_staged_artifacts(data_root: Path, mailbox_key: str, feishu_message_id: str) -> None:
    key_hash = hashlib.sha256(f"{mailbox_key}\0{feishu_message_id}".encode("utf-8")).hexdigest()[:24]
    d = mail_ingest_state_dir(data_root) / "staged_artifacts" / key_hash
    if d.is_dir():
        shutil.rmtree(d, ignore_errors=True)


def commit_staged_message(
    *,
    mail: dict[str, Any],
    source_type: str,
    mailbox_key: str,
    feishu_message_id: str,
    ledger: FeishuLedger,
    vec_conn: sqlite3.Connection,
    stage_primary_fn: Callable[[dict[str, Any], str], dict[str, Any]],
    stage_image_queue_fn: Callable[[dict[str, Any], str, dict[str, Any]], Any],
    stage_snapshot_fn: Callable[[dict[str, Any], str, dict[str, Any]], None],
    publish_fn: Callable[[dict[str, Any], str, dict[str, Any]], Any] | None = None,
    data_root: Path | None = None,
    check_epoch_fn: Callable[[], None] | None = None,
    stage_mask: int = 0,
    staged_payload_path: str | None = None,
    inject_fault_fn: Callable[[str], None] | None = None,
    defer_batch_commit: bool = False,
) -> dict[str, Any]:
    """Execute per-source 3-stage idempotent staging + epoch-gated atomic publish.

    When ``defer_batch_commit=True``, all three stages persist reader-invisible
    artifacts and leave the message ``in_progress`` (NOT ``committed``) with staged
    files intact until the batch-level epoch-bound commit succeeds.
    """
    cur_mask = int(stage_mask)
    primary_meta: dict[str, Any] = {}

    # Stage 1: STAGE_FUNDA_CAPTURE (funda-ai) or STAGE_EMAIL_CHUNKS (sales-notes) -> staged only
    if not (cur_mask & STAGE_PRIMARY_ARCHIVE):
        if inject_fault_fn is not None:
            inject_fault_fn("before_stage_primary")
        primary_meta = stage_primary_fn(mail, source_type) or {}
        if inject_fault_fn is not None:
            inject_fault_fn("after_stage_primary")
        cur_mask |= STAGE_PRIMARY_ARCHIVE
        ledger.update_stage_mask(mailbox_key, feishu_message_id, cur_mask)

    # Stage 2: STAGE_IMAGE_QUEUE -> staged image job only (invisible to live queue)
    if not (cur_mask & STAGE_IMAGE_QUEUE):
        if inject_fault_fn is not None:
            inject_fault_fn("before_stage_image_queue")
        img_job = stage_image_queue_fn(mail, source_type, primary_meta)
        if img_job is not None:
            mail["image_job"] = img_job
        if inject_fault_fn is not None:
            inject_fault_fn("after_stage_image_queue")
        cur_mask |= STAGE_IMAGE_QUEUE
        ledger.update_stage_mask(mailbox_key, feishu_message_id, cur_mask)

    # Stage 3: STAGE_DIGEST_SNAPSHOT -> staged snapshot entry only (invisible to formal digest file)
    if not (cur_mask & STAGE_DIGEST_SNAPSHOT):
        if inject_fault_fn is not None:
            inject_fault_fn("before_stage_snapshot")
        stage_snapshot_fn(mail, source_type, primary_meta)
        if inject_fault_fn is not None:
            inject_fault_fn("after_stage_snapshot")
        cur_mask |= STAGE_DIGEST_SNAPSHOT
        ledger.update_stage_mask(mailbox_key, feishu_message_id, cur_mask)

    if defer_batch_commit:
        assert (cur_mask & STAGE_ALL) == STAGE_ALL
        return {
            "ok": True,
            "stage_mask": cur_mask,
            "primary_meta": primary_meta,
            "deferred_to_batch_commit": True,
        }

    # Final pre-commit epoch check (§4.1(2) item 5) BEFORE publishing to ANY reader-visible store!
    if inject_fault_fn is not None:
        inject_fault_fn("before_epoch_check")
    if check_epoch_fn is not None:
        check_epoch_fn()

    # Final idempotent publish + atomic commit: ONLY when all 3 stage bits are set and epoch valid!
    assert (cur_mask & STAGE_ALL) == STAGE_ALL
    if publish_fn is not None:
        publish_fn(mail, source_type, primary_meta)
    record_ingested_dedupe(
        vec_conn,
        dedupe_key=str(mail["dedupe_key"]),
        gmail_email_id=None,
        rfc_message_id=str(mail.get("rfc_message_id") or ""),
        body_sha256=str(mail.get("body_sha256") or ""),
        source_channel=f"feishu_{mailbox_key}",
        source_msg_id=f"{mailbox_key}:{feishu_message_id}",
    )
    ledger.mark_committed(mailbox_key, feishu_message_id, stage_mask=STAGE_ALL)
    remove_staged_payload(staged_payload_path)
    if data_root is not None:
        remove_staged_artifacts(data_root, mailbox_key, feishu_message_id)
    return {"ok": True, "stage_mask": cur_mask, "primary_meta": primary_meta}


# ---------------------------------------------------------------------------
# Shadow compare report (§3.2(3) items 1-2, §7.1(2) item 4)
# ---------------------------------------------------------------------------


def build_shadow_compare_report(
    *,
    shadow_items: Sequence[Mapping[str, Any]],
    prod_items: Sequence[Mapping[str, Any]],
    date_str: str,
    period: str,
    ingest_backend: str,
    shadow_coverage: Mapping[str, Any] | None = None,
    prod_coverage: Mapping[str, Any] | None = None,
    shadow_failed_reads: int = 0,
    prod_failed_reads: int = 0,
    shift_succeeded: bool = False,
    execution_id: str | None = None,
) -> dict[str, Any]:
    """Compare shadow-scanned Feishu messages against production messages without logging bodies.

    ``all_green`` requires ALL of:
      1. Both shadow and production scans completed without pagination truncation;
      2. Zero detail fetch failures on both shadow and production paths;
      3. Strict 1-to-1 pairing on unique IDs with zero duplicate conflicts, zero production-only
         messages, zero feishu-only messages, zero body-hash diffs, zero image-count diffs,
         and zero source-type routing diffs.
    """
    prod_list = list(prod_items)
    prod_by_rfc: dict[str, list[int]] = {}
    prod_no_rfc_by_sha: dict[str, list[int]] = {}
    for idx, item in enumerate(prod_list):
        rfc = normalize_rfc_message_id(str(item.get("rfc_message_id") or ""))
        bsha = str(item.get("body_sha256") or "")
        if rfc:
            prod_by_rfc.setdefault(rfc, []).append(idx)
        elif bsha:
            prod_no_rfc_by_sha.setdefault(bsha, []).append(idx)

    # Fold duplicate shadow items by (mailbox_key, feishu_message_id) ONLY when all 4 comparison
    # fields match identically; any field conflict records `shadow_duplicate_message_conflict` and
    # fails the shift. Each unique ID participates at most once in pairing.
    deduped_shadow_items: list[Mapping[str, Any]] = []
    seen_shadow_fps: dict[tuple[str, str], tuple[str, str, str, int]] = {}
    shadow_duplicate_conflicts: list[dict[str, Any]] = []
    shadow_missing_message_id = False
    for s in shadow_items:
        s_mb = str(s.get("mailbox_key") or "").strip()
        s_mid = str(s.get("feishu_message_id") or "").strip()
        if not s_mid:
            shadow_missing_message_id = True
        else:
            skey = (s_mb, s_mid)
            fp = (
                str(s.get("body_sha256") or ""),
                normalize_rfc_message_id(str(s.get("rfc_message_id") or "")),
                str(s.get("source_type") or "").strip(),
                int(s.get("image_count") or 0),
            )
            prev_fp = seen_shadow_fps.get(skey)
            if prev_fp is not None:
                if fp != prev_fp:
                    _fp_dict = lambda t: {"body_sha256": t[0], "rfc_message_id": t[1], "source_type": t[2], "image_count": t[3]}
                    shadow_duplicate_conflicts.append(
                        {"mailbox_key": s_mb, "feishu_message_id": s_mid, "first": _fp_dict(prev_fp), "conflict": _fp_dict(fp)}
                    )
                continue
            seen_shadow_fps[skey] = fp
        deduped_shadow_items.append(s)

    matched_by_rfc = 0
    matched_by_sha256 = 0
    hash_only_samples: list[dict[str, Any]] = []
    body_hash_diff_samples: list[dict[str, Any]] = []
    image_count_diffs: list[dict[str, Any]] = []
    source_type_diffs: list[dict[str, Any]] = []
    feishu_only: list[dict[str, Any]] = []
    # Track matched production items 1-to-1 by entry index (each Gmail message ID is distinct),
    # so one Feishu message can never offset two Gmail messages and vice versa.
    matched_prod_indices: set[int] = set()
    pending_no_rfc_by_sha: dict[str, list[Mapping[str, Any]]] = {}

    for s in deduped_shadow_items:
        s_rfc = normalize_rfc_message_id(str(s.get("rfc_message_id") or ""))
        s_sha = str(s.get("body_sha256") or "")
        s_img = int(s.get("image_count") or 0)
        s_mid = str(s.get("feishu_message_id") or "")
        s_mb = str(s.get("mailbox_key") or "")
        s_src = str(s.get("source_type") or "").strip()

        if s_rfc and s_rfc in prod_by_rfc:
            rfc_candidates = prod_by_rfc[s_rfc]
            unmatched_rfc = [idx for idx in rfc_candidates if idx not in matched_prod_indices]
            if not unmatched_rfc:
                feishu_only.append(
                    {
                        "mailbox_key": s_mb,
                        "feishu_message_id": s_mid,
                        "source_type": s_src,
                        "dedupe_key": str(s.get("dedupe_key") or ""),
                        "rfc_message_id": s_rfc,
                        "internal_date_ms": int(s.get("internal_date_ms") or 0),
                        "image_count": s_img,
                        "reason": "rfc_candidates_exhausted",
                    }
                )
                continue
            matched_idx = unmatched_rfc[0]
            p = prod_list[matched_idx]
            matched_by_rfc += 1
            matched_prod_indices.add(matched_idx)
            p_src = str(p.get("source_type") or "").strip()
            if s_src != p_src:
                source_type_diffs.append(
                    {
                        "mailbox_key": s_mb,
                        "feishu_message_id": s_mid,
                        "prod_id": str(p.get("id") or ""),
                        "rfc_message_id": s_rfc,
                        "feishu_source_type": s_src,
                        "prod_source_type": p_src,
                    }
                )
            p_sha = str(p.get("body_sha256") or "")
            if p_sha and s_sha and p_sha != s_sha:
                body_hash_diff_samples.append(
                    {
                        "mailbox_key": s_mb,
                        "feishu_message_id": s_mid,
                        "rfc_message_id": s_rfc,
                        "feishu_body_sha256": s_sha,
                        "prod_body_sha256": p_sha,
                    }
                )
            p_img = int(p.get("image_count") or 0)
            if p_img != s_img:
                image_count_diffs.append(
                    {
                        "mailbox_key": s_mb,
                        "feishu_message_id": s_mid,
                        "rfc_message_id": s_rfc,
                        "feishu_images": s_img,
                        "prod_images": p_img,
                    }
                )
        elif s_sha and s_sha in prod_no_rfc_by_sha:
            pending_no_rfc_by_sha.setdefault(s_sha, []).append(s)
        else:
            feishu_only.append(
                {
                    "mailbox_key": s_mb,
                    "feishu_message_id": s_mid,
                    "source_type": s_src,
                    "dedupe_key": str(s.get("dedupe_key") or ""),
                    "rfc_message_id": s_rfc,
                    "internal_date_ms": int(s.get("internal_date_ms") or 0),
                    "image_count": s_img,
                }
            )

    def _record_no_rfc_pair(s: Mapping[str, Any], matched_idx: int) -> None:
        nonlocal matched_by_sha256
        p = prod_list[matched_idx]
        matched_by_sha256 += 1
        matched_prod_indices.add(matched_idx)
        s_sha = str(s.get("body_sha256") or "")
        s_img = int(s.get("image_count") or 0)
        s_mid = str(s.get("feishu_message_id") or "")
        s_mb = str(s.get("mailbox_key") or "")
        s_src = str(s.get("source_type") or "").strip()
        p_src = str(p.get("source_type") or "").strip()
        if s_src != p_src:
            source_type_diffs.append(
                {
                    "mailbox_key": s_mb,
                    "feishu_message_id": s_mid,
                    "prod_id": str(p.get("id") or ""),
                    "body_sha256": s_sha,
                    "feishu_source_type": s_src,
                    "prod_source_type": p_src,
                }
            )
        hash_only_samples.append(
            {
                "mailbox_key": s_mb,
                "feishu_message_id": s_mid,
                "prod_id": str(p.get("id") or ""),
                "body_sha256": s_sha,
                "reason": "no_rfc_message_id_matched_by_hash",
            }
        )
        p_img = int(p.get("image_count") or 0)
        if p_img != s_img:
            image_count_diffs.append(
                {
                    "mailbox_key": s_mb,
                    "feishu_message_id": s_mid,
                    "body_sha256": s_sha,
                    "feishu_images": s_img,
                    "prod_images": p_img,
                }
            )

    # Order-independent 1-to-1 pairing for no-RFC candidates within each body_sha256 bucket:
    #   Pass 1: exact (body_sha256, source_type, image_count)
    #   Pass 2: (body_sha256, source_type)
    #   Pass 3: remaining body_sha256 (preferring matching image_count before fallback)
    for bsha in sorted(pending_no_rfc_by_sha.keys()):
        rem_shadow = sorted(
            pending_no_rfc_by_sha[bsha],
            key=lambda s: (
                str(s.get("source_type") or "").strip(),
                int(s.get("image_count") or 0),
                str(s.get("mailbox_key") or "").strip(),
                str(s.get("feishu_message_id") or "").strip(),
            ),
        )
        rem_prod = sorted(
            (idx for idx in prod_no_rfc_by_sha[bsha] if idx not in matched_prod_indices),
            key=lambda idx: (
                str(prod_list[idx].get("source_type") or "").strip(),
                int(prod_list[idx].get("image_count") or 0),
                str(prod_list[idx].get("id") or "").strip(),
            ),
        )
        used_s: set[int] = set()
        used_p: set[int] = set()

        # Pass 1: exact source_type + image_count
        for s_i, s in enumerate(rem_shadow):
            s_src = str(s.get("source_type") or "").strip()
            s_img = int(s.get("image_count") or 0)
            match_p = next(
                (
                    idx
                    for idx in rem_prod
                    if idx not in used_p
                    and str(prod_list[idx].get("source_type") or "").strip() == s_src
                    and int(prod_list[idx].get("image_count") or 0) == s_img
                ),
                None,
            )
            if match_p is not None:
                used_s.add(s_i)
                used_p.add(match_p)
                _record_no_rfc_pair(s, match_p)

        # Pass 2: same source_type
        for s_i, s in enumerate(rem_shadow):
            if s_i in used_s:
                continue
            s_src = str(s.get("source_type") or "").strip()
            match_p = next(
                (
                    idx
                    for idx in rem_prod
                    if idx not in used_p
                    and str(prod_list[idx].get("source_type") or "").strip() == s_src
                ),
                None,
            )
            if match_p is not None:
                used_s.add(s_i)
                used_p.add(match_p)
                _record_no_rfc_pair(s, match_p)

        # Pass 3a: remaining with same image_count
        for s_i, s in enumerate(rem_shadow):
            if s_i in used_s:
                continue
            s_img = int(s.get("image_count") or 0)
            match_p = next(
                (
                    idx
                    for idx in rem_prod
                    if idx not in used_p and int(prod_list[idx].get("image_count") or 0) == s_img
                ),
                None,
            )
            if match_p is not None:
                used_s.add(s_i)
                used_p.add(match_p)
                _record_no_rfc_pair(s, match_p)

        # Pass 3b: any remaining prod item with same body_sha256
        for s_i, s in enumerate(rem_shadow):
            if s_i in used_s:
                continue
            match_p = next((idx for idx in rem_prod if idx not in used_p), None)
            if match_p is not None:
                used_s.add(s_i)
                used_p.add(match_p)
                _record_no_rfc_pair(s, match_p)
            else:
                feishu_only.append(
                    {
                        "mailbox_key": str(s.get("mailbox_key") or ""),
                        "feishu_message_id": str(s.get("feishu_message_id") or ""),
                        "source_type": str(s.get("source_type") or "").strip(),
                        "dedupe_key": str(s.get("dedupe_key") or ""),
                        "rfc_message_id": normalize_rfc_message_id(str(s.get("rfc_message_id") or "")),
                        "internal_date_ms": int(s.get("internal_date_ms") or 0),
                        "image_count": int(s.get("image_count") or 0),
                    }
                )

    prod_only: list[dict[str, Any]] = []
    for idx, p in enumerate(prod_list):
        if idx not in matched_prod_indices:
            p_rfc = normalize_rfc_message_id(str(p.get("rfc_message_id") or ""))
            p_sha = str(p.get("body_sha256") or "")
            prod_only.append(
                {
                    "id": str(p.get("id") or ""),
                    "source_type": str(p.get("source_type") or ""),
                    "rfc_message_id": p_rfc,
                    "body_sha256": p_sha,
                }
            )

    def _parse_coverage_explicit(cov: Mapping[str, Any] | None) -> tuple[bool, bool, int]:
        """Return ``(explicitly_present, more_unfetched, failed_reads)``; missing/malformed data is NOT complete."""
        if not isinstance(cov, Mapping) or "more_unfetched" not in cov:
            return False, True, 0
        raw_more = cov.get("more_unfetched")
        if not isinstance(raw_more, bool):
            return False, True, 0
        if "failed_reads" not in cov:
            return False, True, 0
        raw_failed = cov.get("failed_reads")
        if isinstance(raw_failed, bool) or not isinstance(raw_failed, int) or raw_failed < 0:
            return False, True, 0
        more_flag = bool(
            raw_more
            or cov.get("truncated")
            or cov.get("incomplete")
            or (cov.get("complete") is False)
        )
        return True, more_flag, raw_failed

    s_cov = dict(shadow_coverage) if isinstance(shadow_coverage, Mapping) else {}
    p_cov = dict(prod_coverage) if isinstance(prod_coverage, Mapping) else {}
    shadow_cov_present, shadow_more_unfetched, s_cov_failed = _parse_coverage_explicit(shadow_coverage)
    prod_cov_present, prod_more_unfetched, p_cov_failed = _parse_coverage_explicit(prod_coverage)
    eff_shadow_failed = max(int(shadow_failed_reads or 0), s_cov_failed)
    eff_prod_failed = max(int(prod_failed_reads or 0), p_cov_failed)
    shadow_scan_complete = shadow_cov_present and (not shadow_more_unfetched) and (eff_shadow_failed == 0)
    prod_scan_complete = prod_cov_present and (not prod_more_unfetched) and (eff_prod_failed == 0)

    failure_reasons: list[str] = []
    if shadow_missing_message_id:
        failure_reasons.append("shadow_item_missing_message_id")
    if shadow_duplicate_conflicts:
        failure_reasons.append("shadow_duplicate_message_conflict")
    if not shadow_cov_present:
        failure_reasons.append("shadow_coverage_missing")
    elif shadow_more_unfetched:
        failure_reasons.append("shadow_coverage_incomplete")
    if not prod_cov_present:
        failure_reasons.append("prod_coverage_missing")
    elif prod_more_unfetched:
        failure_reasons.append("prod_coverage_incomplete")
    if eff_shadow_failed > 0:
        failure_reasons.append("shadow_read_failed")
    if eff_prod_failed > 0:
        failure_reasons.append("prod_read_failed")
    if prod_only:
        failure_reasons.append("prod_only_messages")
    if feishu_only:
        failure_reasons.append("feishu_only_messages")
    if body_hash_diff_samples:
        failure_reasons.append("body_hash_diff")
    if image_count_diffs:
        failure_reasons.append("image_count_diff")
    if source_type_diffs:
        failure_reasons.append("source_type_mismatch")

    all_green = not failure_reasons
    return {
        "schema": 2,
        "rules_version": SHADOW_COMPARE_RULES_VERSION,
        "date": date_str,
        "period": period,
        "ingest_backend": ingest_backend,
        "generated_at": utc_now_iso(),
        "shadow_total": len(deduped_shadow_items),
        "prod_total": len(prod_items),
        "matched_by_rfc": matched_by_rfc,
        "matched_by_sha256": matched_by_sha256,
        "hash_only_samples": hash_only_samples,
        "body_hash_diff_samples": body_hash_diff_samples,
        "image_count_diffs": image_count_diffs,
        "source_type_diffs": source_type_diffs,
        "shadow_duplicate_conflicts": shadow_duplicate_conflicts,
        "feishu_only_messages": feishu_only,
        "prod_only_messages": prod_only,
        "shadow_coverage": {
            "explicit": shadow_cov_present,
            "pages": int(s_cov.get("pages") or 0),
            "listed": int(s_cov.get("listed") or 0),
            "more_unfetched": shadow_more_unfetched,
            "failed_reads": eff_shadow_failed,
            "mailboxes": dict(s_cov.get("mailboxes") or {}) if isinstance(s_cov.get("mailboxes"), Mapping) else {},
        },
        "prod_coverage": {
            "explicit": prod_cov_present,
            "pages": int(p_cov.get("pages") or 0),
            "listed": int(p_cov.get("listed") or 0),
            "more_unfetched": prod_more_unfetched,
            "failed_reads": eff_prod_failed,
        },
        "shadow_scan_complete": shadow_scan_complete,
        "prod_scan_complete": prod_scan_complete,
        "failed_reads": eff_shadow_failed,
        "prod_failed_reads": eff_prod_failed,
        "all_green_reasons": failure_reasons,
        "all_green": all_green,
        "shift_succeeded": bool(shift_succeeded),
        "execution_id": str(execution_id or "").strip(),
    }


def is_shadow_report_eligible_green(
    report: Mapping[str, Any],
    *,
    required_rules_version: int = SHADOW_COMPARE_RULES_VERSION,
) -> bool:
    """Return True iff a persisted shadow report represents a finalized, complete, all-green shift.

    Requires BOTH coverage paths to carry ``explicit is True``, ``shift_succeeded is True``,
    zero unmatched items on either side, zero duplicate conflicts, AND
    ``rules_version >= required_rules_version``.
    """
    rv = report.get("rules_version")
    if isinstance(rv, bool) or not isinstance(rv, int) or rv < int(required_rules_version):
        return False
    if report.get("all_green") is not True:
        return False
    if report.get("shift_succeeded") is not True:
        return False
    if report.get("shadow_scan_complete") is not True or report.get("prod_scan_complete") is not True:
        return False
    if int(report.get("failed_reads") or 0) > 0 or int(report.get("prod_failed_reads") or 0) > 0:
        return False
    s_cov = report.get("shadow_coverage")
    p_cov = report.get("prod_coverage")
    if not isinstance(s_cov, Mapping) or s_cov.get("more_unfetched") is not False:
        return False
    if s_cov.get("explicit") is not True or s_cov.get("truncated") or s_cov.get("incomplete"):
        return False
    if not isinstance(p_cov, Mapping) or p_cov.get("more_unfetched") is not False:
        return False
    if p_cov.get("explicit") is not True or p_cov.get("truncated") or p_cov.get("incomplete"):
        return False
    if (
        report.get("prod_only_messages")
        or report.get("feishu_only_messages")
        or report.get("body_hash_diff_samples")
        or report.get("shadow_duplicate_conflicts")
    ):
        return False
    if report.get("image_count_diffs") or report.get("source_type_diffs"):
        return False
    return True


def _enumerate_scheduled_shifts(
    start_shift: tuple[str, str],
    end_shift: tuple[str, str],
) -> list[tuple[str, str]]:
    """Enumerate every scheduled AM/PM shift from ``start_shift`` through ``end_shift`` inclusive."""
    order = {"AM": 0, "PM": 1}
    start_d = datetime.strptime(start_shift[0], "%Y-%m-%d").date()
    end_d = datetime.strptime(end_shift[0], "%Y-%m-%d").date()
    out: list[tuple[str, str]] = []
    cur = start_d
    while cur <= end_d:
        ds = cur.isoformat()
        for per in ("AM", "PM"):
            if (ds, order[per]) < (start_shift[0], order[start_shift[1]]):
                continue
            if (ds, order[per]) > (end_shift[0], order[end_shift[1]]):
                continue
            out.append((ds, per))
        cur += timedelta(days=1)
    return out


def _parse_utc_datetime(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        dt = raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    if isinstance(raw, str) and raw.strip():
        try:
            dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    return None


def enumerate_cron_shift_occurrences(
    schedules: Sequence[Mapping[str, Any]],
    *,
    start_dt: datetime,
    as_of: datetime,
    holiday_dates: set[str] | frozenset[str] | Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Enumerate every individual scheduled cron shift occurrence from ``start_dt`` through ``as_of`` inclusive.

    Preserves exact ``scheduled_at`` (UTC) and ``automation_id`` for each cron fire time
    without collapsing multiple scheduled fires on the same ``(date, period)``.
    Non-scheduled days (e.g. weekends on ``1-5`` crons) and explicit ``holiday_dates`` are
    omitted so off-days never count as missing reports.
    """
    from croniter import croniter

    start_utc = start_dt.astimezone(timezone.utc) if start_dt.tzinfo else start_dt.replace(tzinfo=timezone.utc)
    as_of_utc = as_of.astimezone(timezone.utc) if as_of.tzinfo else as_of.replace(tzinfo=timezone.utc)
    if as_of_utc < start_utc:
        return []
    holidays = {str(d).strip() for d in (holiday_dates or ()) if str(d).strip()}
    order = {"AM": 0, "PM": 1}
    raw_occurrences: list[tuple[datetime, int, str, dict[str, Any]]] = []
    for sched in schedules:
        if not isinstance(sched, Mapping):
            continue
        per = str(sched.get("period") or "").strip().upper()
        cron_expr = str(sched.get("cron_expression") or "").strip()
        tz_name = str(sched.get("timezone") or "Asia/Hong_Kong").strip() or "Asia/Hong_Kong"
        aid = str(sched.get("automation_id") or "").strip()
        if per not in order or not cron_expr:
            continue
        tz = ZoneInfo(tz_name)
        base_local = (start_utc - timedelta(seconds=1)).astimezone(tz)
        it = croniter(cron_expr, base_local)
        while True:
            nxt = it.get_next(datetime)
            nxt_local = nxt if nxt.tzinfo is not None else nxt.replace(tzinfo=tz)
            nxt_utc = nxt_local.astimezone(timezone.utc)
            if nxt_utc > as_of_utc:
                break
            if nxt_utc < start_utc:
                continue
            d_str = nxt_local.strftime("%Y-%m-%d")
            if d_str in holidays:
                continue
            raw_occurrences.append(
                (
                    nxt_utc,
                    order[per],
                    aid,
                    {
                        "date": d_str,
                        "period": per,
                        "scheduled_at": nxt_utc,
                        "automation_id": aid,
                    },
                )
            )

    raw_occurrences.sort(key=lambda item: (item[0], item[1], item[2]))
    seen: set[tuple[str, datetime, str]] = set()
    out: list[dict[str, Any]] = []
    for fire_utc, _per_ord, aid, occ in raw_occurrences:
        dedupe = (aid, fire_utc, occ["period"])
        if dedupe not in seen:
            seen.add(dedupe)
            out.append(occ)
    return out


def enumerate_cron_shifts(
    schedules: Sequence[Mapping[str, Any]],
    *,
    start_dt: datetime,
    as_of: datetime,
    holiday_dates: set[str] | frozenset[str] | Sequence[str] | None = None,
) -> list[tuple[str, str]]:
    """Enumerate actual scheduled AM/PM shift ``(date, period)`` entries for each cron occurrence."""
    occs = enumerate_cron_shift_occurrences(
        schedules,
        start_dt=start_dt,
        as_of=as_of,
        holiday_dates=holiday_dates,
    )
    return [(o["date"], o["period"]) for o in occs]


def _normalize_execution_outcomes(
    execution_outcomes: Mapping[tuple[str, str], Any] | Sequence[Mapping[str, Any]] | None,
) -> tuple[
    dict[tuple[str, str], list[dict[str, Any]]] | None,
    dict[str, dict[str, Any]] | None,
    list[dict[str, Any]],
    bool,
]:
    if execution_outcomes is None:
        return None, None, [], False
    by_shift: dict[tuple[str, str], list[dict[str, Any]]] = {}
    by_exec_id: dict[str, dict[str, Any]] = {}
    all_records: list[dict[str, Any]] = []
    has_structured = False
    if isinstance(execution_outcomes, Mapping):
        for k, v in execution_outcomes.items():
            if not isinstance(k, tuple) or len(k) != 2:
                continue
            key = (str(k[0]).strip(), str(k[1]).strip().upper())
            if isinstance(v, Mapping):
                sched_dt = _parse_utc_datetime(v.get("scheduled_at"))
                eid = str(v.get("execution_id") or v.get("automation_execution_id") or "").strip()
                aid = str(v.get("automation_id") or "").strip()
                if eid or sched_dt is not None or aid:
                    has_structured = True
                rec = {
                    "date": key[0],
                    "period": key[1],
                    "status": str(v.get("status") or "").strip().lower(),
                    "execution_id": eid,
                    "automation_id": aid,
                    "scheduled_at": sched_dt,
                }
            else:
                rec = {
                    "date": key[0],
                    "period": key[1],
                    "status": str(v or "").strip().lower(),
                    "execution_id": "",
                    "automation_id": "",
                    "scheduled_at": None,
                }
            by_shift.setdefault(key, []).append(rec)
            all_records.append(rec)
            if rec["execution_id"]:
                by_exec_id[rec["execution_id"]] = rec
        return by_shift, by_exec_id, all_records, has_structured

    has_structured = True
    for item in execution_outcomes:
        if not isinstance(item, Mapping):
            continue
        per = str(item.get("period") or "").strip().upper()
        d_str = str(item.get("date") or "").strip()
        sched_dt = _parse_utc_datetime(item.get("scheduled_at"))
        if not d_str and sched_dt is not None:
            tz_name = str(item.get("timezone") or "Asia/Hong_Kong").strip() or "Asia/Hong_Kong"
            d_str = sched_dt.astimezone(ZoneInfo(tz_name)).strftime("%Y-%m-%d")
        if not d_str or per not in ("AM", "PM"):
            continue
        rec = {
            "date": d_str,
            "period": per,
            "status": str(item.get("status") or "").strip().lower(),
            "execution_id": str(item.get("execution_id") or item.get("automation_execution_id") or "").strip(),
            "automation_id": str(item.get("automation_id") or "").strip(),
            "scheduled_at": sched_dt,
        }
        by_shift.setdefault((d_str, per), []).append(rec)
        all_records.append(rec)
        if rec["execution_id"]:
            by_exec_id[rec["execution_id"]] = rec
    return by_shift, by_exec_id, all_records, has_structured


def candidate_emails_covered_by_formal(
    cand_doc: Mapping[str, Any] | None,
    formal_doc: Mapping[str, Any] | None,
) -> bool:
    """Return True iff every email in ``cand_doc`` is present by non-empty ID in ``formal_doc``."""
    if not isinstance(cand_doc, Mapping) or not isinstance(formal_doc, Mapping):
        return False
    cand_emails, formal_emails = cand_doc.get("emails"), formal_doc.get("emails")
    if not isinstance(cand_emails, list) or not isinstance(formal_emails, list):
        return False
    formal_ids = {
        e["id"].strip() for e in formal_emails
        if isinstance(e, Mapping) and isinstance(e.get("id"), str) and e["id"].strip()
    }
    return all(
        isinstance(e, Mapping) and isinstance(e.get("id"), str) and e["id"].strip() in formal_ids
        for e in cand_emails
    )


def formal_snapshot_shape_error(doc: Mapping[str, Any], *, date_str: str, period: str) -> str | None:
    """Why a digest snapshot doc does not fit ``(date_str, period)``, or None when it does.

    Shared by the digest CLI and the prepare host: right date and period and an ``emails`` list
    of objects.
    """
    if doc.get("date") != date_str:
        return "date_mismatch"
    if doc.get("period") != period:
        return "period_mismatch"
    emails = doc.get("emails")
    if not isinstance(emails, list):
        return "emails_missing"
    if any(not isinstance(e, Mapping) for e in emails):
        return "emails_invalid"
    return None


def formal_backup_usable(
    doc: Any,
    *,
    date_str: str,
    period: str,
    batch_committed: Callable[[str], bool],
) -> bool:
    """Whether a ``.last_committed.json`` doc may stand in for an undecodable formal snapshot.

    Shared by the digest CLI and the prepare host: ``formal_snapshot_shape_error`` passes and,
    for a Feishu batch, ``mail_commit.batch_id`` is committed. Only a doc without the
    ``mail_commit`` key counts as a Gmail snapshot.
    """
    if not isinstance(doc, Mapping) or formal_snapshot_shape_error(doc, date_str=date_str, period=period):
        return False
    if "mail_commit" not in doc:
        return True
    commit = doc["mail_commit"]
    if not isinstance(commit, Mapping):
        return False
    return bool(batch_committed(str(commit.get("batch_id") or "").strip()))


def merge_missing_emails_into_formal(
    base_doc: Mapping[str, Any] | None,
    donor_docs: Sequence[Mapping[str, Any] | None],
) -> tuple[dict[str, Any] | None, bool]:
    """Merge emails from ``donor_docs`` missing in ``base_doc``; return ``(doc, changed)``."""
    if not isinstance(base_doc, Mapping):
        return None, False
    base_emails = base_doc.get("emails")
    if not isinstance(base_emails, list):
        return dict(base_doc), False
    seen = {
        e["id"].strip() for e in base_emails
        if isinstance(e, Mapping) and isinstance(e.get("id"), str) and e["id"].strip()
    }
    extra: list[Any] = []
    for donor in donor_docs:
        if not isinstance(donor, Mapping) or not isinstance(donor.get("emails"), list):
            continue
        for e in donor["emails"]:
            if isinstance(e, Mapping) and isinstance(e.get("id"), str) and e["id"].strip():
                eid = e["id"].strip()
                if eid not in seen:
                    seen.add(eid)
                    extra.append(e)
    if not extra:
        return dict(base_doc), False
    merged_emails = list(base_emails) + extra
    merged = {
        **base_doc,
        "emails": merged_emails,
        "count": len(merged_emails),
        "priority_count": sum(1 for e in merged_emails if isinstance(e, Mapping) and e.get("is_priority")),
    }
    return merged, True


def shadow_verdicts_dir(data_root: Path) -> Path:
    return mail_ingest_state_dir(data_root) / "shadow_verdicts"


def write_shadow_execution_verdict_to_dir(
    verdict_dir: Path,
    *,
    execution_id: str,
    verdict: str,
    ok: bool,
    all_green: bool,
    report_written: bool,
    reason: str | None = None,
    all_green_reasons: Sequence[str] = (),
    period: str = "",
    date_str: str = "",
    ingest_backend: str = "",
    report_sha256: str = "",
    rules_version: int = SHADOW_COMPARE_RULES_VERSION,
) -> Path:
    eid = str(execution_id or "").strip()
    if not eid:
        raise ValueError("execution_id is required to write shadow verdict")
    safe_eid = re.sub(r"[^A-Za-z0-9_.-]+", "_", eid)[:64]
    verdict_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(verdict_dir, 0o700)
    out = verdict_dir / f"verdict_{safe_eid}.json"
    clean_reasons = list(dict.fromkeys(str(r or "").strip()[:200] for r in (all_green_reasons or ()) if str(r or "").strip()))
    clean_reason = str(reason or "").strip()[:200] or None
    if clean_reason and clean_reason not in clean_reasons:
        clean_reasons.insert(0, clean_reason)
    payload = {
        "schema": 1,
        "rules_version": int(rules_version),
        "execution_id": eid,
        "period": str(period or "").strip().upper(),
        "date": str(date_str or "").strip(),
        "ingest_backend": str(ingest_backend or "").strip(),
        "verdict": str(verdict or "unconfirmed").strip(),
        "ok": bool(ok),
        "all_green": bool(all_green),
        "report_written": bool(report_written),
        "reason": clean_reason,
        "all_green_reasons": clean_reasons,
        "report_sha256": str(report_sha256 or "").strip(),
        "recorded_at": utc_now_iso(),
    }
    tmp = out.with_name(f"{out.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, out)
    return out


def write_shadow_execution_verdict(data_root: Path, **kwargs: Any) -> Path:
    return write_shadow_execution_verdict_to_dir(shadow_verdicts_dir(data_root), **kwargs)


def read_shadow_verdict_from_dir(verdict_dir: Path, execution_id: str) -> tuple[dict[str, Any] | None, str]:
    eid = str(execution_id or "").strip()
    if not eid:
        return None, "missing"
    path = verdict_dir / f"verdict_{re.sub(r'[^A-Za-z0-9_.-]+', '_', eid)[:64]}.json"
    try:
        if path.is_symlink():
            return None, "corrupt"
        if not path.exists():
            return None, "missing"
        doc = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None, "corrupt"
    return (doc, "ok") if isinstance(doc, dict) else (None, "corrupt")


def _verify_execution_verdict(
    execution_id: str,
    *,
    verdict_dir: Path,
    report_sha256: str,
    min_rules_version: int,
) -> list[str]:
    """Verify the single authoritative verdict in ``verdict_dir`` matches ``report_sha256``."""
    eid = str(execution_id or "").strip()
    if not eid:
        return []
    reasons: list[str] = []
    add = lambda r: reasons.append(s) if (s := str(r or "").strip()) and s not in reasons else None
    vdoc, vstatus = read_shadow_verdict_from_dir(verdict_dir, eid)
    if vstatus == "missing":
        add("shadow_verdict_missing")
        return reasons
    if vstatus != "ok" or vdoc is None:
        add("shadow_verdict_corrupt")
        return reasons
    if str(vdoc.get("execution_id") or "").strip() != eid:
        add("shadow_verdict_execution_id_mismatch")
    rv = vdoc.get("rules_version")
    if isinstance(rv, bool) or not isinstance(rv, int) or rv < int(min_rules_version):
        add("shadow_rules_version_outdated")
    v_verdict = str(vdoc.get("verdict") or "").strip().lower()
    if v_verdict != "green" or vdoc.get("ok") is not True or vdoc.get("all_green") is not True or vdoc.get("report_written") is not True:
        add(str(vdoc.get("reason") or "").strip() or f"shadow_verdict_{v_verdict or 'unconfirmed'}")
        for item in (vdoc.get("all_green_reasons") if isinstance(vdoc.get("all_green_reasons"), list) else ()):
            add(item)
    else:
        v_sha = str(vdoc.get("report_sha256") or "").strip()
        if not v_sha or not report_sha256 or v_sha != report_sha256:
            add("shadow_verdict_report_mismatch")
    return reasons


def count_consecutive_green_shadow_shifts(
    data_root: Path,
    *,
    required: int = 6,
    expected_shifts: Sequence[tuple[str, str]] | None = None,
    schedules: Sequence[Mapping[str, Any]] | None = None,
    as_of: datetime | None = None,
    holiday_dates: set[str] | frozenset[str] | Sequence[str] | None = None,
    execution_outcomes: Mapping[tuple[str, str], Any] | Sequence[Mapping[str, Any]] | None = None,
    ingest_backend: str | None = None,
    min_rules_version: int = SHADOW_COMPARE_RULES_VERSION,
) -> dict[str, Any]:
    """Count trailing consecutive finalized all-green shifts in ``shadow_reports/`` (§7.2(3)).

    Evaluates continuity against each exact scheduled cron occurrence (``automation_id`` +
    ``scheduled_at`` fire timestamp from cron expression + IANA timezone via ``schedules`` +
    ``as_of``, or explicit ``expected_shifts``), verifies each report's terminal execution
    status and latest shadow execution verdict by ``execution_id``, and counts ONLY reports
    produced under ``rules_version >= min_rules_version``.
    """
    rep_dir = mail_ingest_state_dir(data_root) / "shadow_reports"
    verdict_dir = shadow_verdicts_dir(data_root)
    period_order = {"AM": 0, "PM": 1}
    reports_by_shift: dict[tuple[str, str], list[dict[str, Any]]] = {}
    reports_by_exec_id: dict[str, dict[str, Any]] = {}
    report_sha_by_doc_id: dict[int, str] = {}
    valid_keys: list[tuple[str, str]] = []
    corrupt_count = 0

    if rep_dir.is_dir():
        for path in sorted(rep_dir.glob("shadow_*.json")):
            try:
                raw_bytes = path.read_bytes()
                doc = json.loads(raw_bytes.decode("utf-8"))
            except Exception:
                corrupt_count += 1
                continue
            if not isinstance(doc, dict):
                corrupt_count += 1
                continue
            d_str = str(doc.get("date") or "").strip()
            p_str = str(doc.get("period") or "").strip().upper()
            if len(d_str) != 10 or p_str not in period_order:
                corrupt_count += 1
                continue
            try:
                datetime.strptime(d_str, "%Y-%m-%d")
            except ValueError:
                corrupt_count += 1
                continue
            key = (d_str, p_str)
            report_sha_by_doc_id[id(doc)] = hashlib.sha256(raw_bytes).hexdigest()
            reports_by_shift.setdefault(key, []).append(doc)
            doc_eid = str(doc.get("execution_id") or "").strip()
            if doc_eid:
                reports_by_exec_id[doc_eid] = doc
            valid_keys.append(key)

    valid_keys = sorted(set(valid_keys), key=lambda k: (k[0], period_order[k[1]]))
    occurrences: list[dict[str, Any]]
    if expected_shifts is not None:
        occurrences = [
            {
                "date": str(d).strip(),
                "period": str(p).strip().upper(),
                "scheduled_at": None,
                "automation_id": "",
            }
            for d, p in expected_shifts
        ]
    elif schedules is not None:
        eff_as_of = as_of if as_of is not None else datetime.now(timezone.utc)
        if eff_as_of.tzinfo is None:
            eff_as_of = eff_as_of.replace(tzinfo=timezone.utc)
        lookback_start = eff_as_of - timedelta(days=max(21, int(required) * 4))
        if valid_keys:
            earliest_dt = datetime.strptime(valid_keys[0][0], "%Y-%m-%d").replace(tzinfo=timezone.utc) - timedelta(days=1)
            start_dt = min(earliest_dt, lookback_start)
        else:
            start_dt = lookback_start
        occurrences = enumerate_cron_shift_occurrences(
            schedules,
            start_dt=start_dt,
            as_of=eff_as_of,
            holiday_dates=holiday_dates,
        )
    elif valid_keys:
        occurrences = [
            {
                "date": d,
                "period": p,
                "scheduled_at": None,
                "automation_id": "",
            }
            for d, p in _enumerate_scheduled_shifts(valid_keys[0], valid_keys[-1])
        ]
    else:
        return {
            "consecutive_green": 0,
            "required": int(required),
            "rules_version": int(min_rules_version),
            "ingest_backend": str(ingest_backend or "").strip(),
            "corrupt_reports": corrupt_count,
            "ready_for_cutover": False,
            "shifts": [],
        }

    outcomes_by_shift, outcomes_by_exec_id, all_outcome_recs, has_structured_outcomes = (
        _normalize_execution_outcomes(execution_outcomes)
    )
    target_backend = str(ingest_backend or "").strip()
    if not target_backend and valid_keys:
        latest_docs = reports_by_shift.get(valid_keys[-1]) or []
        latest_doc = latest_docs[-1] if latest_docs else {}
        target_backend = str(latest_doc.get("ingest_backend") or "").strip()

    streak = 0
    shifts_summary: list[dict[str, Any]] = []

    def _entry_base(occ_item: Mapping[str, Any]) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "date": occ_item["date"],
            "period": occ_item["period"],
        }
        if occ_item.get("scheduled_at") is not None:
            entry["scheduled_at"] = occ_item["scheduled_at"].isoformat()
        if occ_item.get("automation_id"):
            entry["automation_id"] = occ_item["automation_id"]
        return entry

    for occ in occurrences:
        d_str = occ["date"]
        p_str = occ["period"]
        occ_sched: datetime | None = occ["scheduled_at"]
        occ_aid: str = occ["automation_id"]
        shift_docs = reports_by_shift.get((d_str, p_str)) or []
        doc: dict[str, Any] | None = None

        if outcomes_by_shift is not None and has_structured_outcomes:
            assert outcomes_by_exec_id is not None
            if occ_sched is not None:
                matching_sched_execs = [
                    r
                    for r in all_outcome_recs
                    if r["period"] == p_str
                    and (not occ_aid or r["automation_id"] == occ_aid)
                    and r["scheduled_at"] is not None
                    and r["scheduled_at"] == occ_sched
                ]
                if not matching_sched_execs:
                    streak = 0
                    if shift_docs:
                        any_known = any(
                            str(sd.get("execution_id") or "").strip() in outcomes_by_exec_id
                            for sd in shift_docs
                        )
                        any_eid = any(str(sd.get("execution_id") or "").strip() for sd in shift_docs)
                        if any_known:
                            fail_reasons = ["execution_schedule_mismatch"]
                        elif any_eid:
                            fail_reasons = ["execution_id_mismatch"]
                        else:
                            fail_reasons = ["missing_report_execution_id"]
                        all_g = bool(shift_docs[-1].get("all_green"))
                    else:
                        fail_reasons = ["missing_execution", "missing_shadow_report"]
                        all_g = False
                    shifts_summary.append(
                        {
                            **_entry_base(occ),
                            "eligible_green": False,
                            "all_green": all_g,
                            "reasons": fail_reasons,
                        }
                    )
                    continue

                matched_exec: dict[str, Any] | None = None
                for cand in reversed(matching_sched_execs):
                    cid = cand["execution_id"]
                    if cid and cid in reports_by_exec_id:
                        matched_exec = cand
                        doc = reports_by_exec_id[cid]
                        break
                if matched_exec is None:
                    matched_exec = matching_sched_execs[-1]
                exec_status = str(matched_exec.get("status") or "").strip().lower()
                if exec_status != "completed":
                    streak = 0
                    shifts_summary.append(
                        {
                            **_entry_base(occ),
                            "eligible_green": False,
                            "all_green": bool(doc.get("all_green")) if doc is not None else False,
                            "reasons": [f"execution_{exec_status or 'incomplete'}"],
                        }
                    )
                    continue
                if doc is None:
                    streak = 0
                    if shift_docs:
                        has_eid = any(str(sd.get("execution_id") or "").strip() for sd in shift_docs)
                        miss_r = ["execution_id_mismatch"] if has_eid else ["missing_report_execution_id"]
                        all_g = bool(shift_docs[-1].get("all_green"))
                    else:
                        miss_r = ["missing_shadow_report"]
                        all_g = False
                    shifts_summary.append(
                        {
                            **_entry_base(occ),
                            "eligible_green": False,
                            "all_green": all_g,
                            "reasons": miss_r,
                        }
                    )
                    continue
            else:
                doc = shift_docs[-1] if shift_docs else None
                if doc is None:
                    streak = 0
                    miss_reasons = ["missing_shadow_report"]
                    if not outcomes_by_shift.get((d_str, p_str)):
                        miss_reasons = ["missing_execution", "missing_shadow_report"]
                    shifts_summary.append(
                        {
                            **_entry_base(occ),
                            "eligible_green": False,
                            "all_green": False,
                            "reasons": miss_reasons,
                        }
                    )
                    continue
                doc_eid = str(doc.get("execution_id") or "").strip()
                if not doc_eid:
                    streak = 0
                    shifts_summary.append(
                        {
                            **_entry_base(occ),
                            "eligible_green": False,
                            "all_green": bool(doc.get("all_green")),
                            "reasons": ["missing_report_execution_id"],
                        }
                    )
                    continue
                matched_exec = outcomes_by_exec_id.get(doc_eid)
                if matched_exec is None:
                    streak = 0
                    shifts_summary.append(
                        {
                            **_entry_base(occ),
                            "eligible_green": False,
                            "all_green": bool(doc.get("all_green")),
                            "reasons": ["execution_id_mismatch"],
                        }
                    )
                    continue
                if (
                    matched_exec.get("date")
                    and matched_exec.get("period")
                    and (matched_exec["date"], matched_exec["period"]) != (d_str, p_str)
                ):
                    streak = 0
                    shifts_summary.append(
                        {
                            **_entry_base(occ),
                            "eligible_green": False,
                            "all_green": bool(doc.get("all_green")),
                            "reasons": ["execution_shift_mismatch"],
                        }
                    )
                    continue
                exec_status = str(matched_exec.get("status") or "").strip().lower()
                if exec_status != "completed":
                    streak = 0
                    shifts_summary.append(
                        {
                            **_entry_base(occ),
                            "eligible_green": False,
                            "all_green": bool(doc.get("all_green")),
                            "reasons": [f"execution_{exec_status or 'incomplete'}"],
                        }
                    )
                    continue
        else:
            doc = shift_docs[-1] if shift_docs else None
            if doc is None:
                streak = 0
                miss_reasons = ["missing_shadow_report"]
                if outcomes_by_shift is not None and not outcomes_by_shift.get((d_str, p_str)):
                    miss_reasons = ["missing_execution", "missing_shadow_report"]
                shifts_summary.append(
                    {
                        **_entry_base(occ),
                        "eligible_green": False,
                        "all_green": False,
                        "reasons": miss_reasons,
                    }
                )
                continue
            if outcomes_by_shift is not None:
                shift_recs = outcomes_by_shift.get((d_str, p_str)) or []
                if not shift_recs:
                    streak = 0
                    shifts_summary.append(
                        {
                            **_entry_base(occ),
                            "eligible_green": False,
                            "all_green": bool(doc.get("all_green")),
                            "reasons": ["missing_execution"],
                        }
                    )
                    continue
                latest_status = str(shift_recs[-1].get("status") or "").strip().lower()
                if latest_status != "completed":
                    streak = 0
                    shifts_summary.append(
                        {
                            **_entry_base(occ),
                            "eligible_green": False,
                            "all_green": bool(doc.get("all_green")),
                            "reasons": [f"execution_{latest_status or 'incomplete'}"],
                        }
                    )
                    continue

        doc_backend = str(doc.get("ingest_backend") or "").strip()
        if target_backend and doc_backend != target_backend:
            streak = 0
            shifts_summary.append(
                {
                    **_entry_base(occ),
                    "eligible_green": False,
                    "all_green": bool(doc.get("all_green")),
                    "reasons": ["backend_mode_mismatch"],
                }
            )
            continue
        doc_eid_for_verdict = str(doc.get("execution_id") or "").strip()
        verdict_reasons = _verify_execution_verdict(
            doc_eid_for_verdict,
            verdict_dir=verdict_dir,
            report_sha256=report_sha_by_doc_id.get(id(doc), ""),
            min_rules_version=min_rules_version,
        )
        rv = doc.get("rules_version")
        rules_outdated = isinstance(rv, bool) or not isinstance(rv, int) or rv < int(min_rules_version)
        eligible = (
            (not verdict_reasons)
            and (not rules_outdated)
            and is_shadow_report_eligible_green(doc, required_rules_version=min_rules_version)
        )
        if eligible:
            streak += 1
        else:
            streak = 0
        reasons = list(doc.get("all_green_reasons") or [])
        if rules_outdated and "shadow_rules_version_outdated" not in reasons:
            reasons.insert(0, "shadow_rules_version_outdated")
        for vr in verdict_reasons:
            if vr not in reasons:
                reasons.insert(0, vr)
        if not eligible and not reasons:
            if doc.get("shift_succeeded") is not True:
                reasons.append("shift_not_succeeded")
            else:
                reasons.append("shadow_report_not_eligible")
        shifts_summary.append(
            {
                **_entry_base(occ),
                "eligible_green": eligible,
                "all_green": bool(doc.get("all_green")) and not verdict_reasons and not rules_outdated,
                "reasons": reasons,
            }
        )
    return {
        "consecutive_green": streak,
        "required": int(required),
        "rules_version": int(min_rules_version),
        "ingest_backend": target_backend,
        "corrupt_reports": corrupt_count,
        "ready_for_cutover": streak >= int(required),
        "shifts": shifts_summary,
    }


def build_failed_shadow_compare_report(
    *,
    date_str: str,
    period: str,
    ingest_backend: str,
    reason: str,
    prod_items: Sequence[Mapping[str, Any]] = (),
    prod_coverage: Mapping[str, Any] | None = None,
    shadow_coverage: Mapping[str, Any] | None = None,
    shadow_failed_reads: int | None = None,
    execution_id: str = "",
    shift_succeeded: bool = True,
) -> dict[str, Any]:
    """Build a failed shadow-compare report while Gmail production finishes normally."""
    clean_reason = str(reason or "shadow_failed").strip()[:200] or "shadow_failed"
    if isinstance(shadow_coverage, Mapping):
        raw_failed = (
            shadow_failed_reads
            if shadow_failed_reads is not None
            else shadow_coverage.get("failed_reads", 0)
        )
        eff_failed = (
            max(0, int(raw_failed))
            if raw_failed is not None and not isinstance(raw_failed, bool)
            else 0
        )
        eff_shadow_cov: dict[str, Any] = {
            "pages": max(0, int(shadow_coverage.get("pages") or 0)),
            "listed": max(0, int(shadow_coverage.get("listed") or 0)),
            "more_unfetched": True,
            "failed_reads": eff_failed,
            "mailboxes": (
                dict(shadow_coverage.get("mailboxes") or {})
                if isinstance(shadow_coverage.get("mailboxes"), Mapping)
                else {}
            ),
            "error": clean_reason,
        }
    else:
        eff_failed = (
            max(0, int(shadow_failed_reads))
            if shadow_failed_reads is not None and not isinstance(shadow_failed_reads, bool)
            else 1
        )
        eff_shadow_cov = {
            "pages": 0,
            "listed": 0,
            "more_unfetched": True,
            "failed_reads": eff_failed,
            "error": clean_reason,
        }
    report = build_shadow_compare_report(
        shadow_items=[],
        prod_items=prod_items,
        date_str=date_str,
        period=period,
        ingest_backend=ingest_backend,
        shadow_coverage=eff_shadow_cov,
        prod_coverage=prod_coverage,
        shadow_failed_reads=eff_failed,
        shift_succeeded=shift_succeeded,
        execution_id=execution_id,
    )
    reasons = [clean_reason] + [r for r in report.get("all_green_reasons", []) if r != clean_reason]
    report["shadow_failed"] = True
    report["shadow_error"] = clean_reason
    report["shadow_scan_complete"] = False
    report["all_green"] = False
    report["all_green_reasons"] = reasons
    return report


def write_shadow_compare_report(
    data_root: Path,
    report: Mapping[str, Any],
    *,
    shift_succeeded: bool | None = None,
) -> Path:
    rep_dir = mail_ingest_state_dir(data_root) / "shadow_reports"
    rep_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(rep_dir, 0o700)
    payload = dict(report)
    if shift_succeeded is not None:
        payload["shift_succeeded"] = bool(shift_succeeded)
    date_str = str(payload.get("date") or "unknown")
    period = str(payload.get("period") or "AM")
    exec_id = str(payload.get("execution_id") or "").strip()
    if exec_id:
        safe_eid = re.sub(r"[^A-Za-z0-9_.-]+", "_", exec_id)[:64]
        out = rep_dir / f"shadow_{date_str}_{period}_{safe_eid}.json"
    else:
        out = rep_dir / f"shadow_{date_str}_{period}.json"
    tmp = out.with_name(f"{out.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, ensure_ascii=False, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, out)
    return out
