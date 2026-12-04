"""Global operations notification targets stored in ``deployment_settings``.

Single global target list (``DALTON_OPS_NOTIFY_TARGETS``) managed by deployment
administrators and read by the channel gateway (system ops alerts), report
delivery failure alerts, and data-task failure receipts.

Storage reuses ``deployment_settings`` (``pgcrypto`` encryption),
``dalton_deployment_settings_meta`` (optimistic-locking revision counter),
``dalton_deployment_settings_audit`` (append-only audit trail), and Redis
``setup_settings:changed`` notifications.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
import json
import logging
import os
import re
from typing import Any

import httpx
from psycopg.errors import ExternalRoutineInvocationException
from psycopg.rows import dict_row

from src.config import env as server_env
from src.dalton.capabilities import (
    CapabilityId,
    has_capability,
    is_channel_target_enabled,
)
from src.dalton.deployment_credentials.store import (
    DeploymentSettingConflictError,
    DeploymentSettingEncryptionUnavailableError,
    DeploymentSettingValidationError,
    _ADVISORY_LOCK_KEY,
    _col,
)
from src.dalton.settings import get_dalton_channel_gateway_url
from src.server.database.encryption import encryption_configured, get_encryption_key
from src.server.database.pool import get_db_connection
from src.server.services.setup_settings import follow as setup_follow

logger = logging.getLogger(__name__)

OPS_NOTIFY_TARGETS_SETTING_KEY = "DALTON_OPS_NOTIFY_TARGETS"
MAX_OPS_NOTIFY_TARGETS = 10

_FEISHU_CHAT_RE = re.compile(r"^feishu:chat:oc_[A-Za-z0-9_-]{3,128}$")
_FEISHU_USER_RE = re.compile(r"^feishu:user:ou_[A-Za-z0-9_-]{3,128}$")
_DISCORD_CHANNEL_RE = re.compile(r"^discord:channel:[0-9]{5,32}$")
_DISCORD_USER_RE = re.compile(r"^discord:user:[0-9]{5,32}$")
_WEIXIN_USER_RE = re.compile(r"^weixin:user:[^\s:]{1,255}$")

_TEST_MESSAGE_TEXT = "Dalton 运维通知测试：该接收位置可正常接收系统与任务异常告警。"
_GATEWAY_TEST_TIMEOUT_S = 15.0


class OpsNotifyTargetsReadError(RuntimeError):
    """Raised when ``DALTON_OPS_NOTIFY_TARGETS`` cannot be decrypted or parsed."""


@dataclass(frozen=True)
class OpsNotifyTargetsSnapshot:
    """Point-in-time snapshot of ``DALTON_OPS_NOTIFY_TARGETS``."""

    revision: int
    configured: bool
    targets: tuple[str, ...]
    updated_at: datetime | None = None


@dataclass(frozen=True)
class OpsNotifyTargetsWriteResult:
    """Outcome of an atomic admin write to ``DALTON_OPS_NOTIFY_TARGETS``."""

    revision: int
    changed: bool
    configured: bool
    targets: tuple[str, ...]


def classify_ops_notify_target(target: str) -> tuple[str, str] | None:
    """Return ``(platform, kind)`` for a canonical ops notify target, or ``None`` if invalid."""
    if not isinstance(target, str) or not target or "\x00" in target or not target.isprintable():
        return None
    if _FEISHU_CHAT_RE.fullmatch(target):
        return ("feishu", "group")
    if _FEISHU_USER_RE.fullmatch(target):
        return ("feishu", "dm")
    if _DISCORD_CHANNEL_RE.fullmatch(target):
        return ("discord", "group")
    if _DISCORD_USER_RE.fullmatch(target):
        return ("discord", "dm")
    if _WEIXIN_USER_RE.fullmatch(target):
        return ("weixin", "dm")
    return None


def is_valid_ops_notify_target_format(target: str) -> bool:
    """Return True when ``target`` matches one of the 5 allowed canonical formats."""
    return classify_ops_notify_target(target) is not None


def validate_single_ops_notify_target(
    raw_target: Any,
    *,
    check_capabilities: bool = True,
    setting_name: str = "target",
) -> str:
    """Validate and normalize a single ops notify target."""
    if not isinstance(raw_target, str):
        raise DeploymentSettingValidationError(
            [{"setting_name": setting_name, "reason": "invalid_target"}]
        )
    cleaned = raw_target.strip()
    if not is_valid_ops_notify_target_format(cleaned):
        raise DeploymentSettingValidationError(
            [{"setting_name": setting_name, "reason": "invalid_target"}]
        )
    if check_capabilities and not is_channel_target_enabled(cleaned):
        raise DeploymentSettingValidationError(
            [{"setting_name": setting_name, "reason": "channel_capability_disabled"}]
        )
    return cleaned


def validate_ops_notify_targets(
    raw_targets: Any,
    *,
    check_capabilities: bool = True,
) -> list[str]:
    """Validate, deduplicate (order-preserving), and capability-check ops notify targets."""
    if not isinstance(raw_targets, (list, tuple)):
        raise DeploymentSettingValidationError(
            [{"setting_name": OPS_NOTIFY_TARGETS_SETTING_KEY, "reason": "invalid_targets_list"}]
        )

    errors: list[dict[str, str]] = []
    deduped: list[str] = []
    seen: set[str] = set()

    for item in raw_targets:
        if not isinstance(item, str):
            errors.append(
                {"setting_name": OPS_NOTIFY_TARGETS_SETTING_KEY, "reason": "invalid_target"}
            )
            continue
        cleaned = item.strip()
        if not is_valid_ops_notify_target_format(cleaned):
            errors.append(
                {"setting_name": OPS_NOTIFY_TARGETS_SETTING_KEY, "reason": "invalid_target"}
            )
            continue
        if cleaned in seen:
            continue
        if check_capabilities and not is_channel_target_enabled(cleaned):
            errors.append(
                {
                    "setting_name": OPS_NOTIFY_TARGETS_SETTING_KEY,
                    "reason": "channel_capability_disabled",
                }
            )
            continue
        seen.add(cleaned)
        deduped.append(cleaned)

    if len(deduped) > MAX_OPS_NOTIFY_TARGETS:
        errors.append(
            {"setting_name": OPS_NOTIFY_TARGETS_SETTING_KEY, "reason": "too_many_targets"}
        )

    if errors:
        raise DeploymentSettingValidationError(errors)
    return deduped


def parse_ops_notify_targets_json(raw: str | None) -> list[str]:
    """Parse stored JSON array plaintext into a deduplicated list of valid targets."""
    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(parsed, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in parsed:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if not cleaned or cleaned in seen or not is_valid_ops_notify_target_format(cleaned):
            continue
        seen.add(cleaned)
        out.append(cleaned)
        if len(out) >= MAX_OPS_NOTIFY_TARGETS:
            break
    return out


_AUDIT_PREFIX_MAP: dict[tuple[str, str], str] = {
    ("feishu", "chat"): "fc",
    ("feishu", "user"): "fu",
    ("discord", "channel"): "dc",
    ("discord", "user"): "du",
    ("weixin", "user"): "wu",
}


def _mask_target_for_audit(target: str) -> str:
    parts = target.split(":", 2)
    if len(parts) != 3:
        return "*"
    short_prefix = _AUDIT_PREFIX_MAP.get((parts[0], parts[1]), parts[0][:2])
    ident = parts[2]
    visible = ident[:4] if len(ident) > 6 else ident[:2]
    return f"{short_prefix}:{visible}*"


def _summarize_targets_fingerprint(targets: Sequence[str]) -> str:
    masked = ",".join(_mask_target_for_audit(t) for t in targets)
    return f"count={len(targets)};{masked}"


async def read_ops_notify_targets(
    *,
    conn: Any = None,
    raise_on_decrypt_error: bool = False,
    filter_enabled: bool = False,
) -> OpsNotifyTargetsSnapshot:
    """Read ``DALTON_OPS_NOTIFY_TARGETS`` and metadata revision in ``REPEATABLE READ``."""

    async def _run(db_conn: Any) -> OpsNotifyTargetsSnapshot:
        async with db_conn.transaction():
            async with db_conn.cursor() as cur:
                await cur.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
                )
                await cur.execute(
                    "SELECT revision FROM dalton_deployment_settings_meta WHERE singleton = TRUE"
                )
                meta_row = await cur.fetchone()
                revision = int(_col(meta_row, 0, "revision")) if meta_row is not None else 0

                if not encryption_configured():
                    await cur.execute(
                        "SELECT 1 FROM deployment_settings WHERE name = %s",
                        (OPS_NOTIFY_TARGETS_SETTING_KEY,),
                    )
                    exists_row = await cur.fetchone()
                    if exists_row is not None and raise_on_decrypt_error:
                        raise OpsNotifyTargetsReadError(
                            f"Encryption key unavailable while reading saved {OPS_NOTIFY_TARGETS_SETTING_KEY}"
                        )
                    return OpsNotifyTargetsSnapshot(
                        revision=revision,
                        configured=False,
                        targets=(),
                        updated_at=None,
                    )

                enc_key = get_encryption_key()
                try:
                    async with db_conn.transaction():
                        await cur.execute(
                            "SELECT pgp_sym_decrypt(value, %s) AS plaintext, updated_at "
                            "FROM deployment_settings WHERE name = %s",
                            (enc_key, OPS_NOTIFY_TARGETS_SETTING_KEY),
                        )
                        row = await cur.fetchone()
                except ExternalRoutineInvocationException as exc:
                    if raise_on_decrypt_error:
                        raise OpsNotifyTargetsReadError(
                            f"Deployment setting {OPS_NOTIFY_TARGETS_SETTING_KEY} failed decryption"
                        ) from exc
                    logger.warning(
                        "Deployment setting %s failed decryption; treating ops notify targets as unconfigured",
                        OPS_NOTIFY_TARGETS_SETTING_KEY,
                    )
                    return OpsNotifyTargetsSnapshot(
                        revision=revision,
                        configured=False,
                        targets=(),
                        updated_at=None,
                    )

                if row is None:
                    return OpsNotifyTargetsSnapshot(
                        revision=revision,
                        configured=False,
                        targets=(),
                        updated_at=None,
                    )

                plaintext = _col(row, 0, "plaintext")
                updated_at = _col(row, 1, "updated_at")
                if raise_on_decrypt_error:
                    if not isinstance(plaintext, str):
                        raise OpsNotifyTargetsReadError(
                            f"Deployment setting {OPS_NOTIFY_TARGETS_SETTING_KEY} has non-string payload"
                        )
                    try:
                        raw_parsed = json.loads(plaintext)
                    except (ValueError, TypeError) as exc:
                        raise OpsNotifyTargetsReadError(
                            f"Deployment setting {OPS_NOTIFY_TARGETS_SETTING_KEY} has invalid JSON payload"
                        ) from exc
                    if not isinstance(raw_parsed, list):
                        raise OpsNotifyTargetsReadError(
                            f"Deployment setting {OPS_NOTIFY_TARGETS_SETTING_KEY} payload is not a JSON list"
                        )
                parsed = parse_ops_notify_targets_json(
                    plaintext if isinstance(plaintext, str) else None
                )
                effective = (
                    [t for t in parsed if is_channel_target_enabled(t)]
                    if filter_enabled
                    else parsed
                )
                return OpsNotifyTargetsSnapshot(
                    revision=revision,
                    configured=True,
                    targets=tuple(effective),
                    updated_at=updated_at if isinstance(updated_at, datetime) else None,
                )

    if conn is not None:
        return await _run(conn)
    async with get_db_connection() as owned:
        return await _run(owned)


async def write_ops_notify_targets(
    targets: Any,
    *,
    expected_revision: int | None,
    actor_user_id: str,
    client_ip: str | None = None,
    conn: Any = None,
    publish_change: bool = True,
) -> OpsNotifyTargetsWriteResult:
    """Atomically save or clear ``DALTON_OPS_NOTIFY_TARGETS`` with optimistic locking, audit, and Redis notice."""
    normalized = validate_ops_notify_targets(targets, check_capabilities=True)

    if not encryption_configured():
        raise DeploymentSettingEncryptionUnavailableError()
    enc_key = get_encryption_key()

    async def _run(db_conn: Any) -> OpsNotifyTargetsWriteResult:
        async with db_conn.transaction():
            async with db_conn.cursor() as cur:
                await cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    (_ADVISORY_LOCK_KEY,),
                )
                await cur.execute(
                    "SELECT revision FROM dalton_deployment_settings_meta "
                    "WHERE singleton = TRUE FOR UPDATE"
                )
                meta_row = await cur.fetchone()
                if meta_row is None:
                    await cur.execute(
                        "INSERT INTO dalton_deployment_settings_meta (singleton, revision) "
                        "VALUES (TRUE, 0) ON CONFLICT DO NOTHING"
                    )
                    await cur.execute(
                        "SELECT revision FROM dalton_deployment_settings_meta "
                        "WHERE singleton = TRUE FOR UPDATE"
                    )
                    meta_row = await cur.fetchone()
                current_revision = int(_col(meta_row, 0, "revision")) if meta_row is not None else 0

                if expected_revision is None or expected_revision != current_revision:
                    raise DeploymentSettingConflictError(
                        "revision_conflict",
                        setting_name=OPS_NOTIFY_TARGETS_SETTING_KEY,
                        current_revision=current_revision,
                    )

                existing_targets: list[str] = []
                had_row = False
                try:
                    async with db_conn.transaction():
                        await cur.execute(
                            "SELECT pgp_sym_decrypt(value, %s) AS plaintext "
                            "FROM deployment_settings WHERE name = %s",
                            (enc_key, OPS_NOTIFY_TARGETS_SETTING_KEY),
                        )
                        existing_row = await cur.fetchone()
                except ExternalRoutineInvocationException as exc:
                    logger.error(
                        "Failed to decrypt existing %s row during save (%s); aborting write",
                        OPS_NOTIFY_TARGETS_SETTING_KEY,
                        type(exc).__name__,
                    )
                    raise DeploymentSettingConflictError(
                        "decrypt_failed",
                        setting_name=OPS_NOTIFY_TARGETS_SETTING_KEY,
                        current_revision=current_revision,
                    ) from exc

                if existing_row is not None:
                    had_row = True
                    raw_plain = _col(existing_row, 0, "plaintext")
                    existing_targets = parse_ops_notify_targets_json(
                        raw_plain if isinstance(raw_plain, str) else None
                    )

                if (not had_row and not normalized) or (
                    had_row and existing_targets == normalized
                ):
                    return OpsNotifyTargetsWriteResult(
                        revision=current_revision,
                        changed=False,
                        configured=bool(normalized),
                        targets=tuple(normalized),
                    )

                if normalized:
                    payload_json = json.dumps(normalized, ensure_ascii=False, separators=(",", ":"))
                    await cur.execute(
                        """
                        INSERT INTO deployment_settings (name, value, updated_at)
                        VALUES (%s, pgp_sym_encrypt(%s, %s), NOW())
                        ON CONFLICT (name) DO UPDATE
                        SET value = EXCLUDED.value, updated_at = NOW()
                        """,
                        (OPS_NOTIFY_TARGETS_SETTING_KEY, payload_json, enc_key),
                    )
                    action = "rotate" if had_row else "set"
                    prev_source = "saved" if had_row else "unset"
                    fingerprint: str | None = _summarize_targets_fingerprint(normalized)
                else:
                    await cur.execute(
                        "DELETE FROM deployment_settings WHERE name = %s",
                        (OPS_NOTIFY_TARGETS_SETTING_KEY,),
                    )
                    action = "clear"
                    prev_source = "saved"
                    fingerprint = None

                new_revision = current_revision + 1
                await cur.execute(
                    """
                    UPDATE dalton_deployment_settings_meta
                    SET revision = %s,
                        updated_at = NOW(),
                        updated_by = %s
                    WHERE singleton = TRUE
                    """,
                    (new_revision, actor_user_id),
                )
                await cur.execute(
                    """
                    INSERT INTO dalton_deployment_settings_audit (
                        revision,
                        actor_user_id,
                        setting_name,
                        action,
                        previous_source,
                        value_fingerprint,
                        client_ip
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        new_revision,
                        actor_user_id,
                        OPS_NOTIFY_TARGETS_SETTING_KEY,
                        action,
                        prev_source,
                        fingerprint,
                        client_ip,
                    ),
                )
                return OpsNotifyTargetsWriteResult(
                    revision=new_revision,
                    changed=True,
                    configured=bool(normalized),
                    targets=tuple(normalized),
                )

    if conn is not None:
        result = await _run(conn)
    else:
        async with get_db_connection() as owned:
            result = await _run(owned)

    if result.changed and publish_change:
        try:
            await setup_follow.publish_changed()
        except Exception as exc:
            logger.warning(
                "Cross-worker deployment settings notification failed (%s)",
                type(exc).__name__,
            )

    return result


def _canonicalize_chat_binding_target(platform: str, chat_address: str) -> str | None:
    """Convert a ``dalton_channel_chat_bindings`` row into a canonical ops notify target."""
    plat = str(platform or "").strip().lower()
    raw = str(chat_address or "").strip()
    if not raw:
        return None
    if plat == "feishu":
        rest = raw[len("feishu:") :] if raw.startswith("feishu:") else raw
        if rest.startswith("chat:"):
            rest = rest[len("chat:") :]
        candidate = f"feishu:chat:{rest}"
        return candidate if _FEISHU_CHAT_RE.fullmatch(candidate) else None
    if plat == "discord":
        rest = raw[len("discord:") :] if raw.startswith("discord:") else raw
        rest = rest.split(":thread:", 1)[0]
        if rest.startswith("channel:"):
            rest = rest[len("channel:") :]
        if "/" in rest:
            rest = rest.rsplit("/", 1)[-1]
        candidate = f"discord:channel:{rest}"
        return candidate if _DISCORD_CHANNEL_RE.fullmatch(candidate) else None
    return None


async def list_ops_notify_target_candidates(
    admin_user_id: str,
    *,
    conn: Any = None,
) -> list[dict[str, Any]]:
    """Return candidate targets from registered chat bindings and the current admin's bound DMs."""
    cleaned_uid = str(admin_user_id or "").strip()

    async def _run(db_conn: Any) -> list[dict[str, Any]]:
        candidates: list[dict[str, Any]] = []
        seen: set[str] = set()

        def _append(target: str | None, label: str | None) -> None:
            if not target or target in seen:
                return
            classified = classify_ops_notify_target(target)
            if classified is None or not is_channel_target_enabled(target):
                return
            seen.add(target)
            platform, kind = classified
            cleaned_label = str(label or "").strip() or target
            candidates.append(
                {
                    "target": target,
                    "platform": platform,
                    "kind": kind,
                    "label": cleaned_label,
                }
            )

        async with db_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT platform, chat_address, chat_name
                FROM dalton_channel_chat_bindings
                ORDER BY updated_at DESC
                """
            )
            for row in await cur.fetchall() or []:
                plat = str(row.get("platform") or "").strip().lower()
                addr = str(row.get("chat_address") or "").strip()
                target = _canonicalize_chat_binding_target(plat, addr)
                _append(target, row.get("chat_name"))

            if cleaned_uid:
                await cur.execute(
                    """
                    SELECT platform, platform_user_id, platform_username
                    FROM dalton_channel_identities
                    WHERE user_id = %s AND platform <> 'weixin'
                    ORDER BY updated_at DESC
                    """,
                    (cleaned_uid,),
                )
                for row in await cur.fetchall() or []:
                    plat = str(row.get("platform") or "").strip().lower()
                    puid = str(row.get("platform_user_id") or "").strip()
                    if not puid:
                        continue
                    if plat == "feishu":
                        target = f"feishu:user:{puid}"
                    elif plat == "discord":
                        target = f"discord:user:{puid}"
                    else:
                        continue
                    _append(target, row.get("platform_username"))

                if has_capability(CapabilityId.CHANNEL_WEIXIN):
                    await cur.execute(
                        """
                        SELECT ilink_user_id, ilink_username
                        FROM dalton_channel_weixin_accounts
                        WHERE user_id = %s
                          AND status = 'active'
                          AND ilink_user_id IS NOT NULL
                        ORDER BY updated_at DESC
                        """,
                        (cleaned_uid,),
                    )
                    for row in await cur.fetchall() or []:
                        wx_uid = str(row.get("ilink_user_id") or "").strip()
                        if not wx_uid:
                            continue
                        _append(f"weixin:user:{wx_uid}", row.get("ilink_username"))

        return candidates

    if conn is not None:
        return await _run(conn)
    async with get_db_connection() as owned:
        return await _run(owned)


def _resolve_internal_service_token() -> str:
    return (
        os.getenv("INTERNAL_SERVICE_TOKEN")
        or getattr(server_env, "INTERNAL_SERVICE_TOKEN", "")
        or ""
    ).strip()


async def send_ops_notify_target_test(
    target: str,
    *,
    timeout_s: float = _GATEWAY_TEST_TIMEOUT_S,
) -> dict[str, Any]:
    """Validate ``target`` and ask the channel gateway to send one plain-text test message."""
    cleaned = validate_single_ops_notify_target(target, check_capabilities=True)
    base_url = get_dalton_channel_gateway_url().strip().rstrip("/")
    token = _resolve_internal_service_token()
    if not base_url or not token:
        return {
            "ok": False,
            "target": cleaned,
            "message_id": None,
            "error_code": "gateway_unconfigured",
            "detail": "渠道网关未配置。",
        }

    url = f"{base_url}/internal/ops-alerts/test"
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            resp = await client.post(
                url,
                headers={
                    "X-Service-Token": token,
                    "Content-Type": "application/json",
                },
                json={"target": cleaned, "text": _TEST_MESSAGE_TEXT},
            )
    except httpx.HTTPError as exc:
        logger.warning(
            "Ops notify target test request failed (%s)",
            type(exc).__name__,
        )
        return {
            "ok": False,
            "target": cleaned,
            "message_id": None,
            "error_code": "gateway_unreachable",
            "detail": "无法连接渠道网关，请确认网关服务运行正常。",
        }

    try:
        data = resp.json()
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}

    if resp.status_code == 200 and data.get("ok") is True:
        return {
            "ok": True,
            "target": cleaned,
            "message_id": data.get("message_id"),
            "error_code": None,
            "detail": None,
        }

    error_code = str(
        data.get("code") or data.get("error") or f"gateway_http_{resp.status_code}"
    )
    detail = str(
        data.get("message")
        or data.get("detail")
        or f"测试消息发送失败（{error_code}）。"
    )
    return {
        "ok": False,
        "target": cleaned,
        "message_id": None,
        "error_code": error_code,
        "detail": detail,
    }
