"""Immutable storage for configured automation report batches.

A report batch is one original-card payload, one Markdown text body, or one
failure text, for one ``report_run_id`` of one automation. Rows land in
``dalton_notify_deliveries``
only after the running execution matches the server-supplied identity and
every configured recipient for that outcome is still authorized. This module
does not send or open a gateway call. Native plan and claim call the helpers
below to re-read these rows; they do not accept a replacement body.

A saved card batch may also store the failure recipients from that same
profile. After a card delivery is a certain terminal failure, one Discord
failure notice can be inserted for those frozen recipients. That notice is a
separate row and is not part of the original card aggregate. Plan and claim
read the native item ledger before authorizing that notice. A sent card item
clears a stale outer failure and skips an unsent notice. An unresolved native
item does not authorize the notice.

Identity arguments are server-sourced. The caller does not name an owner,
task, execution, thread, run, or recipient inside the report body.

Submit and status lock the automation row before the execution row, the same
table order ``settle_execution`` uses. Preference and tier reads during
authorization reuse that connection.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from copy import deepcopy
from typing import Any
from uuid import uuid4

from psycopg.errors import UniqueViolation
from psycopg.rows import dict_row

from src.dalton.capabilities import (
    CapabilityId,
    has_capability,
    is_channel_target_enabled,
)
from src.dalton.channel_targets import parse_channel_target
from src.dalton.company_identity import is_company_system_user
from src.dalton.channels.card_sender import (
    ChannelCardSender,
    card_sender_for,
    card_senders,
)
from src.dalton.notify.card_validate import (
    format_feishu_rejection_reason,
    parse_feishu_rejection_error,
    sanitize_rejection_error_text,
)
from src.dalton.notify.channel_transport import UNCERTAIN_NOTIFY_ERROR_CODES
from src.dalton.report_skills import (
    ReportProfilesUnavailable,
    declared_report_profiles,
    is_declared_report_profile,
)
from src.server.database.pool import get_db_connection

logger = logging.getLogger(__name__)

REPORT_SOURCE = "automation_report"
FAILURE_ALERT_SOURCE = "automation_report_failure_alert"
FAILURE_TARGETS_SOURCE_OPS_SETTINGS = "ops_settings"
FAILURE_TARGETS_SOURCE_PROFILE = "profile"
PAYLOAD_VERSION = 1
# Certain card failures at the attempt cap may notify the saved failure targets.
# Uncertain native codes stay on reconciliation. Permission and route skips do not.
_NON_TERMINAL_CARD_CODES = frozenset(
    {
        "toggle_off",
        "target_removed",
        "target_revoked",
        "target_not_routed",
        "no_authorized_target",
        "profile_invalid",
        "task_disabled",
        "dalton_disabled",
        "report_recovered",
        "not_started",
        "unit_unbound_or_archived",
        "unit_rebound",
        "unit_binding_changed",
        "not_unit_lead_analyst",
        "unit_managed_dm_only",
        "workspace_unreadable",
    }
)
# Native item statuses that are still open. They are not a recovered card and
# they are not a certain card failure.
_UNRESOLVED_NATIVE_ITEM_STATUSES = frozenset(
    {"in_flight", "unknown", "partial", "gateway_restarted"}
)
_RECONCILE_LOCK_ATTEMPTS = 4
GENERAL_CARD_REPORT_PROFILE = "general-card-report"
GENERAL_CARD_REPORT_CAPABILITY_DISABLED_MESSAGE = (
    "当前部署未启用通用卡片报告能力，无法使用 general-card-report。"
)
GENERAL_CARD_REPORT_TARGETS_REQUIRED_MESSAGE = (
    "通用卡片报告的卡片只发给报告卡片目标，请至少配置一个飞书卡片目标（report_targets）。"
)
# Report profiles come from the report skills' own declarations
# (``src/dalton/report_skills.py``); the only profile core adds itself is the
# capability-gated ``GENERAL_CARD_REPORT_PROFILE``.


def is_general_card_report_enabled() -> bool:
    """True when the deployment enables ``FUND_AUTOMATIONS`` (same gate as ``automation_report``)."""
    return has_capability(CapabilityId.FUND_AUTOMATIONS)


class _DynamicReportProfiles(AbstractSet[str]):
    """Set view of skill-declared report profiles plus the capability-gated general card report."""

    @classmethod
    def _from_iterable(cls, it: Any) -> frozenset[str]:
        return frozenset(it)

    def _all(self) -> frozenset[str]:
        profiles = declared_report_profiles()
        if is_general_card_report_enabled():
            return profiles | {GENERAL_CARD_REPORT_PROFILE}
        return profiles

    def __contains__(self, item: object) -> bool:
        if item == GENERAL_CARD_REPORT_PROFILE:
            return is_general_card_report_enabled()
        return is_declared_report_profile(item)

    def __iter__(self) -> Iterator[str]:
        return iter(self._all())

    def __len__(self) -> int:
        return len(self._all())

    def __repr__(self) -> str:
        return repr(self._all())


REPORT_PROFILES: AbstractSet[str] = _DynamicReportProfiles()
MAX_CARDS = 20
MAX_CARD_JSON_BYTES = 262144
MAX_FAILURE_TEXT_CHARS = 2000
MAX_TEXT_CHARS = 40000
MAX_PROFILE_TARGETS = 5
QUIET_MATERIALS = frozenset({"no", "no_change", "no-change"})

_PROFILE_REQUIRED_KEYS = frozenset({"profile", "report_targets"})
_PROFILE_OPTIONAL_KEYS = frozenset({"text_targets", "failure_targets"})
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_REPORT_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_FEISHU_CHAT_TARGET_RE = re.compile(r"^feishu:chat:oc_[A-Za-z0-9_-]{3,128}$")
_FEISHU_USER_TARGET_RE = re.compile(r"^feishu:user:ou_[A-Za-z0-9_-]{3,128}$")
_DISCORD_USER_TARGET_RE = re.compile(r"^discord:user:[0-9]{5,32}$")
_DISCORD_CHANNEL_TARGET_RE = re.compile(r"^discord:channel:[0-9]{5,32}$")
_WEIXIN_USER_TARGET_RE = re.compile(r"^weixin:user:[^\s:]{1,255}$")


async def _fetch_bound_dm_platform_user_id_in_tx(
    cur: Any,
    *,
    owner_user_id: str,
    platform: str,
) -> str:
    """Resolve owner's active DM platform_user_id (new table for weixin, identities for others)."""
    if str(platform or "").strip().lower() == "weixin":
        await cur.execute(
            """
            SELECT ilink_user_id AS platform_user_id
            FROM dalton_channel_weixin_accounts
            WHERE user_id = %s
              AND status = 'active'
              AND ilink_user_id IS NOT NULL
            """,
            (owner_user_id,),
        )
    else:
        await cur.execute(
            """
            SELECT platform_user_id
            FROM dalton_channel_identities
            WHERE user_id = %s AND platform = %s
            """,
            (owner_user_id, platform),
        )
    id_row = await cur.fetchone()
    return (
        str(id_row.get("platform_user_id") or "").strip()
        if isinstance(id_row, Mapping)
        else ""
    )
_FORBIDDEN_KEYS = frozenset(
    {
        "chat_id",
        "open_id",
        "receive_id",
        "union_id",
        "user_id",
        "email",
        "download_url",
        "file_path",
        "local_path",
        "attachment",
        "attachments",
        "artifact",
        "artifacts",
        "images",
        "path",
    }
)
_URL_KEYS = frozenset(
    {"url", "default_url", "pc_url", "ios_url", "android_url", "href"}
)
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^)]*)\)")
_LOCAL_REF_RE = re.compile(
    r"(?:^|[\s\"'(=])(?:"
    r"file://"
    r"|/(?:Users|home|tmp|var|etc|private|opt)/"
    r"|[A-Za-z]:\\"
    r"|\./"
    r"|\.\./"
    r")",
    re.IGNORECASE,
)

# Lock order matches settle_execution: the automation row, then the execution
# row. A joined FOR UPDATE/FOR SHARE of both tables locks the execution first
# and deadlocks with that settlement. The peek is not a lock.
_PEEK_EXECUTION_AUTOMATION_SQL = """
SELECT automation_id::text AS automation_id
FROM automation_executions
WHERE automation_execution_id = %s::uuid
"""

_LOCK_AUTOMATION_FOR_UPDATE_SQL = """
SELECT automation_id::text AS automation_id,
       user_id,
       workspace_id::text AS workspace_id,
       name,
       metadata,
       delivery_config,
       scope,
       notify_storage_mode,
       notify_enabled,
       notify_routes
FROM automations
WHERE automation_id = %s::uuid
FOR UPDATE
"""

_LOCK_AUTOMATION_FOR_SHARE_SQL = """
SELECT automation_id::text AS automation_id,
       user_id,
       workspace_id::text AS workspace_id,
       name,
       metadata,
       delivery_config,
       scope,
       notify_storage_mode,
       notify_enabled,
       notify_routes
FROM automations
WHERE automation_id = %s::uuid
FOR SHARE
"""

_LOCK_EXECUTION_FOR_UPDATE_SQL = """
SELECT automation_execution_id::text AS automation_execution_id,
       automation_id::text AS automation_id,
       status,
       EXTRACT(EPOCH FROM (NOW() - completed_at))::double precision AS completed_age_seconds,
       conversation_thread_id::text AS conversation_thread_id,
       conversation_response_id::text AS conversation_response_id,
       coverage_unit_id::text AS coverage_unit_id,
       coverage_unit_version,
       delivery AS execution_delivery,
       delivery_result AS execution_delivery_result
FROM automation_executions
WHERE automation_execution_id = %s::uuid
  AND automation_id = %s::uuid
FOR UPDATE
"""

_LOCK_EXECUTION_FOR_SHARE_SQL = """
SELECT automation_execution_id::text AS automation_execution_id,
       automation_id::text AS automation_id,
       status,
       EXTRACT(EPOCH FROM (NOW() - completed_at))::double precision AS completed_age_seconds,
       conversation_thread_id::text AS conversation_thread_id,
       conversation_response_id::text AS conversation_response_id,
       coverage_unit_id::text AS coverage_unit_id,
       coverage_unit_version,
       delivery AS execution_delivery,
       delivery_result AS execution_delivery_result
FROM automation_executions
WHERE automation_execution_id = %s::uuid
  AND automation_id = %s::uuid
FOR SHARE
"""

_SELECT_REPORT_ROWS = """
SELECT delivery_id::text AS delivery_id,
       execution_id,
       automation_id,
       user_id,
       channel,
       target,
       status,
       error_code,
       attempt_count,
       payload_json
FROM dalton_notify_deliveries
WHERE automation_id = %s
  AND user_id = %s
  AND COALESCE(payload_json->>'source', '') = 'automation_report'
  AND COALESCE(payload_json->>'report_run_id', '') = %s
ORDER BY target ASC, delivery_id ASC
"""


def parse_report_profile(
    metadata: Any,
) -> tuple[dict[str, Any] | None, str | None]:
    """Return ``(profile, None)`` for a strict report profile.

    ``(None, None)`` means ``report_profile`` is absent. ``(None,
    "profile_invalid")`` means the key is present but not one of the
    configured profiles, or a list, target, or extra key is illegal.
    """
    if not isinstance(metadata, Mapping) or "report_profile" not in metadata:
        return None, None
    raw = metadata.get("report_profile")
    if not isinstance(raw, Mapping):
        return None, "profile_invalid"
    keys = set(raw)
    allowed_keys = _PROFILE_REQUIRED_KEYS | _PROFILE_OPTIONAL_KEYS
    if not _PROFILE_REQUIRED_KEYS <= keys or not keys <= allowed_keys:
        return None, "profile_invalid"
    profile_id = raw.get("profile")
    if not isinstance(profile_id, str) or profile_id not in REPORT_PROFILES:
        return None, "profile_invalid"
    report_targets = _clean_target_list(raw.get("report_targets"), outcome="cards")
    if report_targets is None:
        return None, "profile_invalid"
    if "failure_targets" in raw:
        failure_targets = _clean_target_list(
            raw.get("failure_targets"), outcome="failure_text"
        )
        if failure_targets is None:
            return None, "profile_invalid"
    else:
        failure_targets = None
    if "text_targets" in raw:
        text_targets = _clean_target_list(raw.get("text_targets"), outcome="text")
        if text_targets is None:
            return None, "profile_invalid"
    else:
        text_targets = None
    # A report needs somewhere to send. failure_targets alone is not enough.
    # General card report delivers cards to report_targets, so report_targets must be non-empty.
    # For other profiles, text_targets counts only when that key is present.
    if profile_id == GENERAL_CARD_REPORT_PROFILE:
        if not report_targets:
            return None, "profile_invalid"
    elif text_targets is None:
        if not report_targets:
            return None, "profile_invalid"
    elif not report_targets and not text_targets:
        return None, "profile_invalid"
    return {
        "profile": profile_id,
        "report_targets": report_targets,
        "failure_targets": failure_targets,
        "text_targets": text_targets,
    }, None


def validate_report_profile_metadata_for_rest(metadata: Mapping[str, Any]) -> None:
    """Validate ``metadata.report_profile`` for REST create/update with actionable errors."""
    raw = metadata.get("report_profile")
    if isinstance(raw, Mapping):
        raw_profile = str(raw.get("profile") or "").strip()
        if raw_profile == GENERAL_CARD_REPORT_PROFILE:
            if not is_general_card_report_enabled():
                raise ValueError(GENERAL_CARD_REPORT_CAPABILITY_DISABLED_MESSAGE)
            raw_report_targets = raw.get("report_targets")
            if not isinstance(raw_report_targets, list) or not any(
                isinstance(item, str) and item.strip() for item in raw_report_targets
            ):
                raise ValueError(GENERAL_CARD_REPORT_TARGETS_REQUIRED_MESSAGE)
    try:
        parsed, err = parse_report_profile(metadata)
    except ReportProfilesUnavailable as exc:
        raise ValueError(
            f"Report types of skill {exc.skill!r} are temporarily unavailable; please retry"
        ) from exc
    if err or parsed is None:
        raise ValueError(
            "Invalid metadata.report_profile: must provide a valid profile and delivery targets"
        )


def automation_has_validated_report_profile(automation: Any) -> bool:
    """True only when ``automation["metadata"]`` carries a valid report profile."""
    if not isinstance(automation, Mapping):
        return False
    parsed, err = parse_report_profile(automation.get("metadata"))
    return parsed is not None and err is None


def held_delivery_configured(delivery_config: Any) -> bool:
    """True when ordinary held delivery methods are configured on the task."""
    if not isinstance(delivery_config, Mapping):
        return False
    methods = delivery_config.get("methods")
    if not isinstance(methods, list):
        return False
    return any(isinstance(item, str) and item.strip() for item in methods)


def is_automation_report_payload(payload: Any) -> bool:
    """True when ``payload`` is a saved automation report body."""
    return isinstance(payload, Mapping) and payload.get("source") == REPORT_SOURCE


def is_failure_alert_payload(payload: Any) -> bool:
    """True when ``payload`` is the one failure notice for a saved card batch."""
    return isinstance(payload, Mapping) and payload.get("source") == FAILURE_ALERT_SOURCE


CARD_LIMIT_EXCEEDED_ERROR_CODE = "card_limit_exceeded"
NON_RETRYABLE_CARD_ERROR_CODES = frozenset(
    {"attempts_exhausted", CARD_LIMIT_EXCEEDED_ERROR_CODE}
)


def card_delivery_is_terminal(
    row: Mapping[str, Any],
    *,
    max_attempts: int = 3,
) -> bool:
    """True when a saved card row has exhausted certain retries.

    ``failed`` with ``attempt_count >= max_attempts``, ``attempts_exhausted``,
    or ``card_limit_exceeded`` is terminal. Uncertain codes and permission or
    route skips are not.
    """
    status = str(row.get("status") or "").strip().lower()
    code = str(row.get("error_code") or "").strip().lower()
    if status != "failed" or not code:
        return False
    if code in UNCERTAIN_NOTIFY_ERROR_CODES or code in _NON_TERMINAL_CARD_CODES:
        return False
    if code in NON_RETRYABLE_CARD_ERROR_CODES:
        return True
    try:
        attempt = int(row.get("attempt_count") or 0)
    except (TypeError, ValueError):
        return False
    return attempt >= max(1, int(max_attempts))


def failure_target_snapshot_of(payload: Mapping[str, Any]) -> list[str] | None:
    """Return the frozen failure recipients, or None when the key was never stored."""
    if "failure_target_snapshot" not in payload:
        return None
    raw = payload.get("failure_target_snapshot")
    if not isinstance(raw, list):
        return None
    cleaned: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            return None
        cleaned.append(item.strip())
    return cleaned


def failure_alert_text(
    *,
    profile: str,
    report_run_id: str,
    terminal_rows: Sequence[Mapping[str, Any]],
) -> str:
    """Short notice naming only the card targets that are already terminal.

    The text is fixed when the notice is first inserted. A later card failure
    does not extend it.
    """
    lines = [
        f"profile: {profile}",
        f"report_run_id: {report_run_id}",
        "Failed targets:",
    ]
    ordered = sorted(terminal_rows, key=lambda row: str(row.get("target") or ""))
    for row in ordered:
        target = str(row.get("target") or "").strip()
        code = str(row.get("error_code") or "").strip().lower()
        channel = str(row.get("channel") or "").strip().lower()
        if not channel and ":" in target:
            channel = target.split(":", 1)[0].strip().lower()
        try:
            attempt = int(row.get("attempt_count") or 0)
        except (TypeError, ValueError):
            attempt = 0
        line = f"- {target}: {code} attempt {attempt}"
        raw_error_message = str(row.get("error_message") or "").strip()
        explicit_feishu_code = row.get("feishu_code") or row.get("platform_error_code")
        reason = ""
        if channel == "feishu" and (raw_error_message or explicit_feishu_code):
            try:
                reason = format_feishu_rejection_reason(
                    raw_error_message,
                    feishu_code=explicit_feishu_code,
                )
            except Exception:
                try:
                    fallback = sanitize_rejection_error_text(raw_error_message)
                except Exception:
                    # The alert must still go out; drop the unformattable error text.
                    fallback = ""
                reason = f"飞书返回: {fallback}" if fallback else "飞书拒收（错误原文无法解析）"
        elif raw_error_message:
            try:
                reason = sanitize_rejection_error_text(raw_error_message)
            except Exception:
                reason = ""
        if reason:
            line = f"{line} ({reason})"
        lines.append(line)
    return "\n".join(lines)


def build_failure_alert_payload(
    *,
    report_payload: Mapping[str, Any],
    execution_id: str,
    terminal_rows: Sequence[Mapping[str, Any]],
    failure_targets: Sequence[str],
) -> dict[str, Any]:
    """Build the immutable failure-notice body for one saved card batch.

    The digest covers the notice text only. Cards, credentials, paths, and the
    research body are not stored on this payload.
    """
    profile = str(report_payload.get("profile") or "")
    report_run_id = str(report_payload.get("report_run_id") or "")
    text = failure_alert_text(
        profile=profile,
        report_run_id=report_run_id,
        terminal_rows=terminal_rows,
    )
    digest = automation_report_content_sha256(
        profile=profile,
        content_kind="failure_text",
        cards=None,
        failure_text=text,
    )
    summary: list[dict[str, Any]] = []
    for row in sorted(terminal_rows, key=lambda item: str(item.get("target") or "")):
        try:
            attempt = int(row.get("attempt_count") or 0)
        except (TypeError, ValueError):
            attempt = 0
        summary.append(
            {
                "target": str(row.get("target") or "").strip(),
                "error_code": str(row.get("error_code") or "").strip().lower(),
                "attempt_count": attempt,
            }
        )
    payload: dict[str, Any] = {
        "source": FAILURE_ALERT_SOURCE,
        "version": PAYLOAD_VERSION,
        "original_execution_id": execution_id,
        "original_report_run_id": report_run_id,
        "original_content_sha256": str(report_payload.get("content_sha256") or ""),
        "owner_user_id": str(report_payload.get("owner_user_id") or ""),
        "automation_id": str(report_payload.get("automation_id") or ""),
        "profile": profile,
        "report_run_id": report_run_id,
        "first_execution_id": execution_id,
        "target_snapshot": list(failure_targets),
        "expected_item_count": 1,
        "content_kind": "failure_text",
        "failure_text": text,
        "content_sha256": digest,
        "failed_card_targets": summary,
    }
    if report_payload.get("failure_targets_source") == FAILURE_TARGETS_SOURCE_OPS_SETTINGS:
        payload["failure_targets_source"] = FAILURE_TARGETS_SOURCE_OPS_SETTINGS
    return payload


def automation_report_content_sha256(
    *,
    profile: str,
    content_kind: str,
    cards: list[dict[str, Any]] | None,
    failure_text: str | None,
    text: Any = None,
) -> str:
    """SHA-256 of the canonical report body.

    Key order does not change the digest. List order and string text do.
    Card and failure digests omit ``text`` so a resubmit of a saved batch
    still matches. A text body stores ``text`` and nulls the other two.
    """
    if content_kind == "text":
        canonical: dict[str, Any] = {
            "profile": profile,
            "content_kind": content_kind,
            "cards": None,
            "failure_text": None,
            "text": text,
        }
    elif content_kind == "cards":
        canonical = {
            "profile": profile,
            "content_kind": content_kind,
            "cards": cards,
            "failure_text": None,
        }
    else:
        canonical = {
            "profile": profile,
            "content_kind": content_kind,
            "cards": None,
            "failure_text": failure_text,
        }
    raw = json.dumps(
        canonical,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _rewrite_report_card_node(
    node: Any,
    *,
    public_base: str | None,
    thread_id: str | None,
    workspace_id: str | None,
    url_key: bool = False,
) -> Any:
    from src.dalton.notify.dispatch import (
        build_workspace_file_deep_link,
        classify_external_workspace_destination,
        rewrite_workspace_links_for_external,
    )

    if isinstance(node, str):
        if url_key:
            cls = classify_external_workspace_destination(node)
            if cls["kind"] == "workspace_file":
                url = build_workspace_file_deep_link(
                    cls,
                    public_base=public_base,
                    thread_id=thread_id,
                    workspace_id=workspace_id,
                )
                return url if url else None
            if cls["kind"] == "local_preview":
                return None
            return node
        return rewrite_workspace_links_for_external(
            node,
            public_base=public_base,
            thread_id=thread_id,
            workspace_id=workspace_id,
        )
    if isinstance(node, list):
        rebuilt: list[Any] = []
        for item in node:
            res = _rewrite_report_card_node(
                item,
                public_base=public_base,
                thread_id=thread_id,
                workspace_id=workspace_id,
                url_key=False,
            )
            if res is not None:
                rebuilt.append(res)
        return rebuilt
    if isinstance(node, Mapping):
        # Handle open_url behavior / button elements gracefully when no public URL exists
        if node.get("type") == "open_url":
            rewritten_behavior: dict[str, Any] = {}
            dropped_url = False
            for k, v in node.items():
                is_url = isinstance(k, str) and k.casefold() in _URL_KEYS
                rv = _rewrite_report_card_node(
                    v,
                    public_base=public_base,
                    thread_id=thread_id,
                    workspace_id=workspace_id,
                    url_key=is_url,
                )
                if is_url and rv is None:
                    dropped_url = True
                    continue
                rewritten_behavior[k] = rv
            if dropped_url and not any(
                isinstance(k, str) and k.casefold() in _URL_KEYS
                for k in rewritten_behavior
            ):
                return None
            return rewritten_behavior

        rewritten_map: dict[str, Any] = {}
        for k, v in node.items():
            is_url = isinstance(k, str) and k.casefold() in _URL_KEYS
            rv = _rewrite_report_card_node(
                v,
                public_base=public_base,
                thread_id=thread_id,
                workspace_id=workspace_id,
                url_key=is_url,
            )
            if is_url and rv is None:
                continue
            rewritten_map[k] = rv
        # If a button lost all open_url behaviors because public_base is local/absent, degrade to plain markdown text
        if (
            rewritten_map.get("tag") == "button"
            and isinstance(node.get("behaviors"), list)
            and node.get("behaviors")
            and not rewritten_map.get("behaviors")
        ):
            text_obj = rewritten_map.get("text")
            btn_label = (
                str(text_obj.get("content") or "").strip()
                if isinstance(text_obj, Mapping)
                else ""
            )
            return {
                "tag": "markdown",
                "content": f"{btn_label or '报告文件'}（请在网页工作区查看）",
            }
        return rewritten_map
    return node


def _rewrite_automation_report_inputs(
    *,
    cards: Any,
    failure_text: Any,
    text: Any,
    thread_id: str | None,
    workspace_id: str | None,
) -> tuple[Any, Any, Any]:
    """Rewrite workspace file links in report inputs before card/text validation."""
    from src.dalton.notify.dispatch import (
        normalize_public_web_base_url,
        rewrite_workspace_links_for_external,
    )
    from src.dalton.settings import get_dalton_public_app_url

    public_base = normalize_public_web_base_url(get_dalton_public_app_url())
    new_text = (
        rewrite_workspace_links_for_external(
            text,
            public_base=public_base,
            thread_id=thread_id,
            workspace_id=workspace_id,
        )
        if isinstance(text, str)
        else text
    )
    new_failure = (
        rewrite_workspace_links_for_external(
            failure_text,
            public_base=public_base,
            thread_id=thread_id,
            workspace_id=workspace_id,
        )
        if isinstance(failure_text, str)
        else failure_text
    )
    if isinstance(cards, list):
        new_cards = _rewrite_report_card_node(
            deepcopy(cards),
            public_base=public_base,
            thread_id=thread_id,
            workspace_id=workspace_id,
        )
    else:
        new_cards = cards
    return new_cards, new_failure, new_text


def prepare_automation_report_content(
    *,
    profile: str,
    cards: Any,
    failure_text: Any,
    text: Any = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate exactly one of cards, text, or failure text.

    Ordinary https and http markdown links are kept. Attachment keys, local
    paths, and ``IMG:`` markers are refused on cards, text, and failure text.
    ``strip()`` decides whether a text body is empty. The saved text, its
    length, and its digest keep the original characters. Returns ``(None,
    code)`` on refusal.
    """
    if profile not in REPORT_PROFILES:
        return None, "profile_invalid"
    if failure_text is not None and not isinstance(failure_text, str):
        return None, "invalid_failure_text"
    if text is not None and not isinstance(text, str):
        return None, "invalid_text"
    failure = failure_text.strip() if isinstance(failure_text, str) else ""
    raw_text = text if isinstance(text, str) else ""
    has_failure = bool(failure)
    has_body = bool(raw_text.strip())
    if cards is None:
        card_list: list[Any] | None = None
    elif not isinstance(cards, list):
        return None, "invalid_card"
    else:
        card_list = cards
    has_cards = bool(card_list)
    supplied = sum(1 for flag in (has_cards, has_failure, has_body) if flag)
    if supplied > 1:
        return None, "mixed_outcome"
    if card_list is not None and not has_cards and not has_failure and not has_body:
        return None, "invalid_card"
    if supplied == 0:
        return None, "missing_content"
    if has_body:
        if len(raw_text) > MAX_TEXT_CHARS:
            return None, "content_too_large"
        if _scan_string(raw_text, url_key=False):
            return None, "invalid_text"
        digest = automation_report_content_sha256(
            profile=profile,
            content_kind="text",
            cards=None,
            failure_text=None,
            text=raw_text,
        )
        return {
            "content_kind": "text",
            "cards": None,
            "failure_text": None,
            "text": raw_text,
            "content_sha256": digest,
            "expected_item_count": 1,
        }, None
    if has_failure:
        if len(failure) > MAX_FAILURE_TEXT_CHARS:
            return None, "content_too_large"
        if _scan_string(failure, url_key=False):
            return None, "invalid_failure_text"
        digest = automation_report_content_sha256(
            profile=profile,
            content_kind="failure_text",
            cards=None,
            failure_text=failure,
        )
        return {
            "content_kind": "failure_text",
            "cards": None,
            "failure_text": failure,
            "content_sha256": digest,
            "expected_item_count": 1,
        }, None
    assert card_list is not None
    stored, card_err = prepare_card_batch(card_list, report_card_sender())
    if card_err or stored is None:
        return None, card_err or "invalid_card"
    digest = automation_report_content_sha256(
        profile=profile,
        content_kind="cards",
        cards=stored,
        failure_text=None,
    )
    return {
        "content_kind": "cards",
        "cards": stored,
        "failure_text": None,
        "content_sha256": digest,
        "expected_item_count": len(stored),
    }, None


def prepare_card_batch(
    card_list: Sequence[Any],
    sender: ChannelCardSender | None,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Check one card batch against ``sender`` and the batch limits; split oversized cards.

    Returns ``(stored_cards, None)`` or ``(None, code)``. Shared by saved
    reports and card pushes so both store the same bytes.
    """
    if len(card_list) == 1 and isinstance(card_list[0], list):
        card_list = card_list[0]
    if not card_list or len(card_list) > MAX_CARDS:
        return None, "invalid_card"
    if sender is None:
        return None, "invalid_card"
    stored: list[dict[str, Any]] = []
    for item in card_list:
        if not isinstance(item, Mapping):
            return None, "invalid_card"
        copied = deepcopy(dict(item))
        if _validate_card(copied, sender):
            return None, "invalid_card"
        if sender.fits_one_message(copied):
            stored.append(copied)
        else:
            chunks, split_err = sender.split_card(copied)
            if split_err:
                return None, split_err
            for chunk in chunks:
                if _validate_card(chunk, sender):
                    return None, "invalid_card"
                stored.append(chunk)
    if not stored or len(stored) > MAX_CARDS:
        return None, "invalid_card"
    try:
        encoded = json.dumps(
            stored, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    except (TypeError, ValueError):
        return None, "invalid_card"
    if len(encoded) > MAX_CARD_JSON_BYTES:
        return None, "content_too_large"
    return stored, None


def aggregate_report_delivery(
    rows: Sequence[Mapping[str, Any]],
    expected_targets: Sequence[str],
) -> tuple[str, bool]:
    """Return ``(status, delivery_confirmed)`` for one saved batch.

    Confirmed only when every intended target has its own ``sent`` row and
    none of those rows carries an error. ``unknown``, ``partial``, ``failed``,
    ``pending``, and ``skipped`` stay unconfirmed. An uncertain error code
    (including ``partial`` and ``in_flight``) reports ``unknown``.
    """
    expected = [str(target) for target in expected_targets]
    by_target: dict[str, str] = {}
    uncertain = False
    any_failed = False
    any_pending = False
    any_error = False
    for row in rows:
        code = str(row.get("error_code") or "").strip().lower()
        if code:
            any_error = True
        if code in UNCERTAIN_NOTIFY_ERROR_CODES:
            uncertain = True
        status = str(row.get("status") or "").strip().lower()
        if status == "failed":
            any_failed = True
        elif status == "pending":
            any_pending = True
        by_target[str(row.get("target") or "")] = status
    if uncertain:
        return "unknown", False
    covered = bool(expected) and all(by_target.get(target) == "sent" for target in expected)
    same_set = set(by_target) == set(expected) and len(rows) == len(expected)
    if covered and same_set and not any_error:
        return "sent", True
    if any_failed and not any_pending:
        return "failed", False
    return "pending", False


async def submit_automation_report(
    *,
    user_id: str,
    workspace_id: str,
    thread_id: str,
    run_id: str,
    automation_id: str,
    execution_id: str,
    report_run_id: str,
    material: str,
    cards: list[dict[str, Any]] | None = None,
    failure_text: str | None = None,
    text: str | None = None,
    conn: Any = None,
    resolve_enabled_fn: Callable[[str | None], Awaitable[bool]] | None = None,
    resolve_overrides_fn: Callable[[str | None], Awaitable[dict[str, bool]]] | None = None,
    resolve_targets_fn: Callable[[str | None], Awaitable[list[str]]] | None = None,
    resolve_routes_fn: Callable[[str | None], Awaitable[dict[str, list[str]]]] | None = None,
    is_admin_fn: Callable[[str | None], Awaitable[bool]] | None = None,
    continues_run_id: str | None = None,
) -> dict[str, Any]:
    """Register one report batch, or return the immutable batch already saved.

    ``material="yes"`` stores every configured recipient for that outcome, or
    stores nothing. ``no``, ``no_change``, and ``no-change`` store nothing.
    The same body submitted by a later running execution of the same task
    returns the first payload and the first target snapshot.
    ``continues_run_id`` is the execution's recorded run when this turn is a
    retry or approval resume of it (``check_execution_identity``).
    """
    action = "submit"
    identity = _clean_identity(
        user_id=user_id,
        workspace_id=workspace_id,
        thread_id=thread_id,
        run_id=run_id,
        automation_id=automation_id,
        execution_id=execution_id,
        continues_run_id=continues_run_id,
    )
    early = _early_identity_code(identity)
    if early:
        return _error(action, early, "Server run identity does not match a running automation execution.")
    cleaned_run = str(report_run_id or "").strip()
    if not _REPORT_RUN_ID_RE.fullmatch(cleaned_run):
        return _error(action, "invalid_report_run_id", "report_run_id is not an allowed token.")
    if material == "yes":
        quiet = False
    elif material in QUIET_MATERIALS:
        quiet = True
    else:
        return _error(action, "invalid_material", "material must be yes, no, no_change, or no-change.")
    content_supplied = _content_supplied(cards, failure_text, text)
    missing_profile_notify: dict[str, Any] | None = None

    async def _run_submit_tx() -> dict[str, Any]:
        nonlocal missing_profile_notify
        async with get_db_connection(conn) as owned:
            async with owned.transaction():
                async with owned.cursor(row_factory=dict_row) as cur:
                    await cur.execute(
                        "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                        (identity["automation_id"], cleaned_run),
                    )
                    row = await lock_report_execution(
                        cur, identity["execution_id"], for_update=True
                    )
                    code = check_execution_identity(row, identity)
                    if code:
                        return _error(action, code, "Server run identity does not match this execution.")
                    assert row is not None
                    parsed, profile_err = parse_report_profile(row.get("metadata"))
                    if profile_err or parsed is None:
                        from src.dalton.services.report_delivery import (
                            claim_missing_report_profile_notice,
                        )

                        claimed_attempt = await claim_missing_report_profile_notice(cur, row)
                        if claimed_attempt is not None:
                            missing_profile_notify = {
                                "owner_user_id": str(row.get("user_id") or "").strip(),
                                "automation_id": str(row.get("automation_id") or "").strip(),
                                "automation_name": row.get("name"),
                                "execution_id": str(
                                    row.get("automation_execution_id")
                                    or identity.get("execution_id")
                                    or ""
                                ).strip(),
                                "attempts": claimed_attempt,
                            }
                        return _error(action, "profile_invalid", "Automation metadata has no valid report profile.")
                    if quiet:
                        if content_supplied:
                            return _error(
                                action,
                                "quiet_with_content",
                                "A no-change report cannot include cards, text, or failure text.",
                            )
                        return {
                            "ok": True,
                            "action": action,
                            "quiet": True,
                            "report_run_id": cleaned_run,
                            "delivery_confirmed": False,
                            "created": False,
                        }
                    rewritten_cards, rewritten_failure_text, rewritten_text = (
                        _rewrite_automation_report_inputs(
                            cards=cards,
                            failure_text=failure_text,
                            text=text,
                            thread_id=str(
                                row.get("conversation_thread_id")
                                or identity.get("thread_id")
                                or ""
                            ).strip()
                            or None,
                            workspace_id=str(
                                row.get("workspace_id")
                                or identity.get("workspace_id")
                                or ""
                            ).strip()
                            or None,
                        )
                    )
                    prepared, content_err = prepare_automation_report_content(
                        profile=str(parsed["profile"]),
                        cards=rewritten_cards,
                        failure_text=rewritten_failure_text,
                        text=rewritten_text,
                    )
                    if content_err or prepared is None:
                        return _error(
                            action,
                            content_err or "invalid_card",
                            "Report content is not a bounded original card batch, text body, or failure text.",
                            report_run_id=cleaned_run,
                        )
                    existing = await _load_report_rows(
                        cur,
                        automation_id=str(row["automation_id"]),
                        user_id=str(row["user_id"]),
                        report_run_id=cleaned_run,
                        lock=True,
                    )
                    upgrade_delete_ids: list[str] = []
                    if not existing:
                        resent = await _load_resent_card_push_rows(
                            cur,
                            automation_id=str(row["automation_id"]),
                            report_run_id=cleaned_run,
                        )
                        if resent:
                            resent_result = _resent_in_chat_result(
                                resent,
                                report_run_id=cleaned_run,
                                profile=str(parsed["profile"]),
                            )
                            if resent_result["content_sha256"] != prepared["content_sha256"]:
                                return _error(
                                    action,
                                    "content_conflict",
                                    "This report_run_id was already resent from a chat with a different body.",
                                )
                            return resent_result
                    if existing:
                        if _same_saved_body(
                            existing,
                            prepared["content_sha256"],
                            profile=str(parsed["profile"]),
                            prepared=prepared,
                        ):
                            return _success_from_rows(existing, created=False)
                        if not _can_upgrade_oversized_legacy_card_batch(existing, prepared):
                            return _error(
                                action,
                                "content_conflict",
                                "This report_run_id is already saved with a different body.",
                            )
                        upgrade_delete_ids = [
                            str(old_row.get("delivery_id") or "").strip()
                            for old_row in existing
                            if str(old_row.get("delivery_id") or "").strip()
                        ]
                    if await _execution_has_other_report(
                        cur,
                        execution_id=str(row["automation_execution_id"]),
                        report_run_id=cleaned_run,
                    ):
                        return _error(
                            action,
                            "execution_batch_conflict",
                            "This execution already has a different report batch.",
                        )
                    from src.dalton.notify.delivery_mutex import (
                        execution_has_upstream_delivery,
                    )

                    if execution_has_upstream_delivery(
                        row.get("execution_delivery"),
                        row.get("execution_delivery_result"),
                    ) or held_delivery_configured(row.get("delivery_config")):
                        return _error(
                            action,
                            "held_delivery_configured",
                            "This report profile cannot also use held delivery methods.",
                        )
                    exec_unit_id = str(row.get("coverage_unit_id") or "").strip()
                    exec_unit_ver = row.get("coverage_unit_version")
                    gate_include_chats: bool | None = None
                    content_kind = str(prepared["content_kind"])
                    resolved_failure_targets, failure_targets_source = (
                        await _resolve_failure_targets(parsed, conn=owned)
                    )
                    is_ops_failure_text = (
                        content_kind == "failure_text"
                        and failure_targets_source == FAILURE_TARGETS_SOURCE_OPS_SETTINGS
                    )
                    if content_kind == "failure_text" and not resolved_failure_targets:
                        logger.info(
                            "report_failure_text_silenced source=%s automation_id=%s execution_id=%s report_run_id=%s",
                            failure_targets_source,
                            str(row["automation_id"]),
                            str(row["automation_execution_id"]),
                            cleaned_run,
                        )
                        return {
                            "ok": True,
                            "action": action,
                            "quiet": True,
                            "code": "no_failure_targets",
                            "report_run_id": cleaned_run,
                            "profile": str(parsed["profile"]),
                            "content_kind": "failure_text",
                            "delivery_confirmed": False,
                            "status": "skipped",
                            "targets": [],
                            "results": [],
                            "created": False,
                        }
                    from src.dalton.settings import is_coverage_units_enabled

                    if is_coverage_units_enabled() and not is_ops_failure_text:
                        from src.dalton.notify.dispatch import (
                            _normalize_coverage_unit_version,
                            _resolve_unit_managed_notify_gate,
                        )

                        gate_ok, gate_reason, _, gate_include_chats = (
                            await _resolve_unit_managed_notify_gate(
                                str(row["user_id"]),
                                str(row.get("workspace_id") or ""),
                                _automation_view(row),
                                stamped_unit_id=exec_unit_id,
                                stamped_unit_version=_normalize_coverage_unit_version(exec_unit_ver),
                                conn=owned,
                            )
                        )
                        if not gate_ok:
                            return _error(
                                action,
                                gate_reason or "not_unit_lead_analyst",
                                "Coverage unit handoff or binding state no longer permits sending this report.",
                            )
                    targets, auth_code = await _authorize_all_targets(
                        cur,
                        owned,
                        owner_user_id=str(row["user_id"]),
                        automation=_automation_view(row),
                        profile=parsed,
                        content_kind=content_kind,
                        include_chat_targets=gate_include_chats,
                        ops_failure_targets=(
                            resolved_failure_targets if is_ops_failure_text else None
                        ),
                        failure_targets_source=(
                            failure_targets_source if content_kind == "failure_text" else None
                        ),
                        resolve_enabled_fn=resolve_enabled_fn,
                        resolve_overrides_fn=resolve_overrides_fn,
                        resolve_targets_fn=resolve_targets_fn,
                        resolve_routes_fn=resolve_routes_fn,
                        is_admin_fn=is_admin_fn,
                    )
                    if auth_code or not targets:
                        return _error(
                            action,
                            auth_code or "no_authorized_target",
                            "Not every configured recipient is currently authorized.",
                        )
                    for did in upgrade_delete_ids:
                        await cur.execute(
                            "DELETE FROM dalton_notify_deliveries WHERE delivery_id = %s::uuid",
                            (did,),
                        )
                    payload = _build_payload(
                        profile=parsed,
                        prepared=prepared,
                        report_run_id=cleaned_run,
                        execution_id=str(row["automation_execution_id"]),
                        owner_user_id=str(row["user_id"]),
                        automation_id=str(row["automation_id"]),
                        targets=targets,
                        failure_target_snapshot=resolved_failure_targets,
                        failure_targets_source=failure_targets_source,
                        coverage_unit_id=exec_unit_id or None,
                        coverage_unit_version=exec_unit_ver,
                    )
                    await _insert_rows(
                        cur,
                        execution_id=str(row["automation_execution_id"]),
                        automation_id=str(row["automation_id"]),
                        user_id=str(row["user_id"]),
                        targets=targets,
                        payload=payload,
                    )
                    stored = await _load_report_rows(
                        cur,
                        automation_id=str(row["automation_id"]),
                        user_id=str(row["user_id"]),
                        report_run_id=cleaned_run,
                        lock=True,
                    )
                    return _success_from_rows(stored, created=True)

    try:
        result = await _run_submit_tx()
    except UniqueViolation:
        return _error(
            action,
            "execution_batch_conflict",
            "This execution already has a delivery row for one of these recipients.",
        )

    if missing_profile_notify is not None:
        from src.dalton.services.report_delivery import (
            finalize_missing_report_profile_notice,
            notify_owner_missing_report_profile_once,
        )

        claimed_attempt = int(missing_profile_notify.pop("attempts"))
        sent_ok = False
        err_reason: str | None = None
        try:
            sent_ok, err_reason = await notify_owner_missing_report_profile_once(
                **missing_profile_notify
            )
        except Exception as exc:
            sent_ok = False
            err_reason = type(exc).__name__
        await finalize_missing_report_profile_notice(
            automation_id=missing_profile_notify["automation_id"],
            attempts=claimed_attempt,
            sent_ok=sent_ok,
            error=err_reason,
            conn=conn,
        )
    return result


async def read_automation_report_status(
    *,
    user_id: str,
    workspace_id: str,
    thread_id: str,
    run_id: str,
    automation_id: str,
    execution_id: str,
    report_run_id: str,
    conn: Any = None,
    continues_run_id: str | None = None,
) -> dict[str, Any]:
    """Read one saved batch for a running execution of the same task and owner.

    The current execution must match the server identity. The batch itself may
    have been saved by an earlier execution. This read does not send or insert.
    """
    action = "status"
    identity = _clean_identity(
        user_id=user_id,
        workspace_id=workspace_id,
        thread_id=thread_id,
        run_id=run_id,
        automation_id=automation_id,
        execution_id=execution_id,
        continues_run_id=continues_run_id,
    )
    early = _early_identity_code(identity)
    if early:
        return _error(action, early, "Server run identity does not match a running automation execution.")
    cleaned_run = str(report_run_id or "").strip()
    if not _REPORT_RUN_ID_RE.fullmatch(cleaned_run):
        return _error(action, "invalid_report_run_id", "report_run_id is not an allowed token.")
    async with get_db_connection(conn) as owned:
        async with owned.transaction():
            async with owned.cursor(row_factory=dict_row) as cur:
                row = await lock_report_execution(
                    cur, identity["execution_id"], for_update=False
                )
                code = check_execution_identity(row, identity)
                if code:
                    return _error(action, code, "Server run identity does not match this execution.")
                assert row is not None
                existing = await _load_report_rows(
                    cur,
                    automation_id=str(row["automation_id"]),
                    user_id=str(row["user_id"]),
                    report_run_id=cleaned_run,
                    lock=False,
                )
                if not existing:
                    resent = await _load_resent_card_push_rows(
                        cur,
                        automation_id=str(row["automation_id"]),
                        report_run_id=cleaned_run,
                    )
                    if resent:
                        parsed, _ = parse_report_profile(row.get("metadata"))
                        result = _resent_in_chat_result(
                            resent,
                            report_run_id=cleaned_run,
                            profile=str((parsed or {}).get("profile") or ""),
                            action=action,
                        )
                        result["found"] = True
                        result.pop("created", None)
                        return result
                    return {
                        "ok": True,
                        "action": action,
                        "found": False,
                        "delivery_confirmed": False,
                        "report_run_id": cleaned_run,
                    }
                existing = await _attach_failed_delivery_details(cur, existing)
                result = _success_from_rows(existing, created=False)
                result["action"] = action
                result["found"] = True
                result.pop("created", None)
                return result


def _clean_target_list(raw: Any, *, outcome: str) -> list[str] | None:
    if not isinstance(raw, list) or len(raw) > MAX_PROFILE_TARGETS:
        return None
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            return None
        target = item.strip()
        if target in seen or not _target_allowed(target, outcome=outcome):
            return None
        seen.add(target)
        cleaned.append(target)
    return cleaned


def _target_allowed(target: str, *, outcome: str) -> bool:
    if any(ch.isspace() for ch in target):
        return False
    if outcome == "cards":
        # Saved card targets are canonical and use the report card sender.
        # Whether that channel is on is checked when sending.
        parsed = parse_channel_target(target)
        return (
            parsed is not None
            and parsed.canonical == target
            and _report_card_sender_for(parsed) is not None
        )
    if outcome in ("text", "failure_text"):
        return bool(
            _FEISHU_CHAT_TARGET_RE.fullmatch(target)
            or _FEISHU_USER_TARGET_RE.fullmatch(target)
            or _DISCORD_USER_TARGET_RE.fullmatch(target)
            or _DISCORD_CHANNEL_TARGET_RE.fullmatch(target)
            or _WEIXIN_USER_TARGET_RE.fullmatch(target)
        )
    return False


async def _resolve_primary_admin_dm_targets(conn: Any) -> list[str]:
    """Resolve enabled DM targets for the primary administrator as ops fallback."""
    try:
        from src.dalton.access_tiers import get_primary_admin_user_id
        from src.dalton.notify.failure_receipts import _resolve_dm_targets_in_tx

        admin_uid = str((await get_primary_admin_user_id(conn=conn)) or "").strip()
        if not admin_uid:
            return []
        pairs = await _resolve_dm_targets_in_tx(
            conn,
            admin_uid,
            explicit_targets=None,
            allow_bound_fallback=True,
            allow_group_targets=False,
        )
        return [
            tgt
            for _ch, tgt in pairs
            if _target_allowed(tgt, outcome="failure_text") and is_channel_target_enabled(tgt)
        ]
    except Exception as exc:
        logger.warning(
            "Failed to resolve primary admin DM fallback targets (%s)",
            type(exc).__name__,
        )
        return []


async def _resolve_failure_targets(
    profile: Mapping[str, Any],
    *,
    conn: Any,
) -> tuple[list[str], str]:
    """Return ``(targets, source)`` for report failure alerts.

    - Explicit ``failure_targets`` list on ``profile`` (including ``[]``) acts as
      a per-task override (``source="profile"``).
    - When omitted (``None``), reads global ``DALTON_OPS_NOTIFY_TARGETS``:
      - Non-empty enabled targets -> use them.
      - Explicitly saved empty list (``configured=True, targets=[]``) -> silence.
      - Unconfigured (``configured=False``) or read/decrypt error (logged at
        WARNING) -> fall back to the primary administrator's DM targets.
    """
    explicit = profile.get("failure_targets")
    if explicit is not None:
        if not isinstance(explicit, list) or any(not isinstance(item, str) for item in explicit):
            return [], FAILURE_TARGETS_SOURCE_PROFILE
        return list(explicit), FAILURE_TARGETS_SOURCE_PROFILE

    from src.dalton.ops_notify_targets import read_ops_notify_targets

    try:
        snapshot = await read_ops_notify_targets(
            conn=conn,
            raise_on_decrypt_error=True,
            filter_enabled=False,
        )
    except Exception as exc:
        logger.warning(
            "Failed to read global ops notify targets (%s); falling back to primary admin DM",
            type(exc).__name__,
        )
        fallback_targets = await _resolve_primary_admin_dm_targets(conn)
        return fallback_targets, FAILURE_TARGETS_SOURCE_OPS_SETTINGS

    raw_targets = [
        t for t in snapshot.targets if _target_allowed(t, outcome="failure_text")
    ]
    targets = [t for t in raw_targets if is_channel_target_enabled(t)]
    if targets:
        return targets, FAILURE_TARGETS_SOURCE_OPS_SETTINGS
    if snapshot.configured and len(snapshot.targets) == 0:
        logger.info("report_failure_targets_silenced_ops_targets_empty")
        return [], FAILURE_TARGETS_SOURCE_OPS_SETTINGS
    if snapshot.configured:
        logger.warning(
            "Global ops notify targets were all filtered out by disabled channel capabilities; "
            "falling back to primary admin DM"
        )
    else:
        logger.warning(
            "Global ops notify targets are not configured; falling back to primary admin DM"
        )
    fallback_targets = await _resolve_primary_admin_dm_targets(conn)
    return fallback_targets, FAILURE_TARGETS_SOURCE_OPS_SETTINGS


def _outcome_targets(profile: Mapping[str, Any], content_kind: str) -> list[str] | None:
    """Recipients for one saved outcome.

    Text uses ``text_targets`` when that key is a list, including an empty
    list. ``None`` means the key was omitted, so text falls back to
    ``report_targets``. Cards stay on ``report_targets``.
    """
    if content_kind == "cards":
        raw = profile.get("report_targets")
    elif content_kind == "failure_text":
        raw = profile.get("failure_targets")
    elif content_kind == "text":
        chosen = profile.get("text_targets")
        raw = profile.get("report_targets") if chosen is None else chosen
    else:
        return None
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        return None
    return list(raw)


def report_card_sender() -> ChannelCardSender | None:
    """The card sender whose format ``automation_report`` cards use.

    Always the first sender registered in the capability table, so profile
    checks, card preparation and delivery items agree on one format. It does
    not depend on the channel switch; sending does. When a second card channel
    needs report cards, pick the sender by target instead.
    """
    senders = card_senders(enabled_only=False)
    return senders[0] if senders else None


def _report_card_sender_for(target: Any) -> ChannelCardSender | None:
    """``target``'s card sender when it is the report card sender, else ``None``."""
    sender = card_sender_for(target, enabled_only=False)
    return sender if sender is not None and sender is report_card_sender() else None


def _validate_card(card: Mapping[str, Any], sender: ChannelCardSender) -> str | None:
    if not sender.is_card(card):
        return "invalid_card"
    return _scan_value(card)


def _scan_value(value: Any, *, url_key: bool = False) -> str | None:
    if value is None or isinstance(value, (bool, int, float)):
        return None
    if isinstance(value, str):
        return _scan_string(value, url_key=url_key)
    if isinstance(value, list):
        for item in value:
            found = _scan_value(item)
            if found:
                return found
        return None
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str) or key.casefold() in _FORBIDDEN_KEYS:
                return "invalid_card"
            found = _scan_value(item, url_key=key.casefold() in _URL_KEYS)
            if found:
                return found
        return None
    return "invalid_card"


def _scan_string(value: str, *, url_key: bool) -> str | None:
    folded = value.casefold()
    if "__img__" in folded or "IMG:" in value:
        return "invalid_card"
    for match in _MD_IMAGE_RE.finditer(value):
        dest = match.group(1).strip()
        if not dest.lower().startswith(("https://", "http://")):
            return "invalid_card"
    if _LOCAL_REF_RE.search(value):
        return "invalid_card"
    if url_key and not value.lower().startswith(("https://", "http://")):
        return "invalid_card"
    return None


def _content_supplied(cards: Any, failure_text: Any, text: Any = None) -> bool:
    if cards is not None:
        return True
    if text is not None:
        if not isinstance(text, str) or text.strip():
            return True
    if failure_text is None:
        return False
    if isinstance(failure_text, str):
        return bool(failure_text.strip())
    return True


def _clean_identity(
    *,
    user_id: str,
    workspace_id: str,
    thread_id: str,
    run_id: str,
    automation_id: str,
    execution_id: str,
    continues_run_id: str | None = None,
) -> dict[str, str]:
    identity = {
        "user_id": str(user_id or "").strip(),
        "workspace_id": str(workspace_id or "").strip(),
        "thread_id": str(thread_id or "").strip(),
        "run_id": str(run_id or "").strip(),
        "automation_id": str(automation_id or "").strip(),
        "execution_id": str(execution_id or "").strip(),
    }
    continues = str(continues_run_id or "").strip()
    if continues:
        identity["continues_run_id"] = continues
    return identity


def _early_identity_code(identity: Mapping[str, str]) -> str | None:
    if not all(identity.get(key) for key in (
        "user_id",
        "workspace_id",
        "thread_id",
        "run_id",
        "automation_id",
        "execution_id",
    )):
        return "not_automation_run"
    if not _UUID_RE.fullmatch(identity["execution_id"]):
        return "invalid_execution"
    return None


def check_execution_identity(
    row: Mapping[str, Any] | None,
    identity: Mapping[str, str],
) -> str | None:
    if row is None:
        return "invalid_execution"
    if str(row.get("user_id") or "").strip() != identity["user_id"]:
        return "owner_mismatch"
    row_workspace = str(row.get("workspace_id") or "").strip().lower()
    if not row_workspace or row_workspace != identity["workspace_id"].lower():
        return "workspace_mismatch"
    row_automation = str(row.get("automation_id") or "").strip().lower()
    if not row_automation or row_automation != identity["automation_id"].lower():
        return "not_automation_run"
    row_thread = str(row.get("conversation_thread_id") or "").strip().lower()
    if not row_thread or row_thread != identity["thread_id"].lower():
        return "thread_mismatch"
    # A retry or approval resume of the execution's run reports for it after
    # the firing settled: the row still names the run it continues.
    continues = identity.get("continues_run_id")
    row_run = str(row.get("conversation_response_id") or "").strip().lower()
    if not row_run or row_run != (continues or identity["run_id"]).lower():
        return "run_mismatch"
    if not continues and str(row.get("status") or "").strip().lower() != "running":
        return "execution_not_running"
    return None


async def verify_automation_execution_identity(
    *,
    user_id: str,
    workspace_id: str,
    thread_id: str,
    run_id: str,
    automation_id: str,
    execution_id: str,
    continues_run_id: str | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Verify server run identity against ``automations`` + ``automation_executions``.

    Returns the locked execution/task row dict when ``check_execution_identity``
    passes, or ``None`` on any mismatch, invalid UUID, or lookup error.
    """
    identity = _clean_identity(
        user_id=user_id,
        workspace_id=workspace_id,
        thread_id=thread_id,
        run_id=run_id,
        automation_id=automation_id,
        execution_id=execution_id,
        continues_run_id=continues_run_id,
    )
    if _early_identity_code(identity) is not None:
        return None
    if not _UUID_RE.fullmatch(identity["automation_id"]):
        return None
    try:
        async with get_db_connection(conn) as owned:
            async with owned.transaction():
                async with owned.cursor(row_factory=dict_row) as cur:
                    row = await lock_report_execution(
                        cur,
                        identity["execution_id"],
                        for_update=False,
                    )
                    if check_execution_identity(row, identity) is not None:
                        return None
                    return row
    except Exception as exc:
        logger.warning(
            "Could not verify automation execution %s for automation %s: %s",
            execution_id,
            automation_id,
            exc,
        )
        return None


def _automation_view(row: Mapping[str, Any]) -> dict[str, Any]:
    metadata = row.get("metadata")
    view: dict[str, Any] = {
        "automation_id": str(row.get("automation_id") or "").strip(),
        "user_id": str(row.get("user_id") or "").strip(),
        "name": str(row.get("name") or "").strip() or "automation",
        "metadata": dict(metadata) if isinstance(metadata, Mapping) else {},
    }
    if row.get("scope") is not None:
        view["scope"] = str(row.get("scope") or "").strip()
    if row.get("notify_storage_mode") is not None:
        view["notify_storage_mode"] = str(row.get("notify_storage_mode") or "").strip()
    if "notify_enabled" in row:
        view["notify_enabled"] = row.get("notify_enabled")
    if "notify_routes" in row:
        view["notify_routes"] = row.get("notify_routes")
    return view


def _payload_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    if isinstance(raw, Mapping):
        return dict(raw)
    return {}


def _normalized_cards_digest(
    profile: str,
    cards: Sequence[Any],
) -> str | None:
    if not profile or not cards:
        return None
    sender = report_card_sender()
    if sender is None:
        return None
    normalized_cards = sender.prepare_cards(cards).cards
    if len(normalized_cards) == 1 and isinstance(normalized_cards[0], list):
        normalized_cards = normalized_cards[0]
    if not normalized_cards or not all(isinstance(card, Mapping) for card in normalized_cards):
        return None
    return automation_report_content_sha256(
        profile=profile,
        content_kind="cards",
        cards=[dict(card) for card in normalized_cards],
        failure_text=None,
    )


def _same_saved_body(
    rows: Sequence[Mapping[str, Any]],
    digest: str,
    *,
    profile: str | None = None,
    prepared: Mapping[str, Any] | None = None,
) -> bool:
    """True when every saved row is this report source and carries ``digest``
    (or matches the incoming cards after normalizing both saved and incoming cards).

    The digest was computed before insert. Replay compares that stored field
    first and only normalizes both sides for card batches when raw digests
    differ (e.g. pre-normalization legacy batches replayed with the same cards).
    """
    if not rows:
        return False
    incoming_norm_digest: str | None = None
    incoming_norm_computed = False
    for row in rows:
        payload = _payload_dict(row.get("payload_json"))
        if payload.get("source") != REPORT_SOURCE:
            return False
        if payload.get("content_sha256") == digest:
            continue
        if (
            not profile
            or not isinstance(prepared, Mapping)
            or prepared.get("content_kind") != "cards"
            or payload.get("content_kind") != "cards"
            or str(payload.get("profile") or "") != profile
        ):
            return False
        saved_cards = payload.get("cards")
        incoming_cards = prepared.get("cards")
        if not isinstance(saved_cards, list) or not isinstance(incoming_cards, list):
            return False
        if not incoming_norm_computed:
            incoming_norm_digest = _normalized_cards_digest(profile, incoming_cards)
            incoming_norm_computed = True
        if incoming_norm_digest is None:
            return False
        saved_norm_digest = _normalized_cards_digest(profile, saved_cards)
        if saved_norm_digest != incoming_norm_digest:
            return False
    return True


def _can_upgrade_oversized_legacy_card_batch(
    rows: Sequence[Mapping[str, Any]],
    prepared: Mapping[str, Any],
) -> bool:
    """Allow replacing an unconfirmed oversized single-card batch with its split chunks."""
    if not rows or prepared.get("content_kind") != "cards":
        return False
    sender = report_card_sender()
    if sender is None:
        return False
    new_cards = prepared.get("cards")
    if (
        not isinstance(new_cards, list)
        or not new_cards
        or not all(isinstance(c, Mapping) and sender.fits_one_message(c) for c in new_cards)
    ):
        return False
    first_payload = _payload_dict(rows[0].get("payload_json"))
    old_digest = str(first_payload.get("content_sha256") or "")
    old_cards = first_payload.get("cards")
    if (
        not old_digest
        or not isinstance(old_cards, list)
        or len(old_cards) != 1
        or not isinstance(old_cards[0], Mapping)
        or sender.fits_one_message(old_cards[0])
    ):
        return False
    for row in rows:
        payload = _payload_dict(row.get("payload_json"))
        if payload.get("source") != REPORT_SOURCE or payload.get("content_kind") != "cards":
            return False
        if str(payload.get("content_sha256") or "") != old_digest:
            return False
        status = str(row.get("status") or "").strip().lower()
        if status not in {"failed", "pending"}:
            return False
    new_fp = sender.body_fingerprint(new_cards)
    if sender.body_fingerprint(old_cards) == new_fp:
        return True
    resplit, split_err = sender.split_card(old_cards[0])
    if split_err:
        return False
    return sender.body_fingerprint(resplit) == new_fp


def _snapshot_of(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    payload = _payload_dict(rows[0].get("payload_json")) if rows else {}
    raw = payload.get("target_snapshot")
    if isinstance(raw, list) and all(isinstance(item, str) and item for item in raw):
        return list(raw)
    return []


def _target_status_entry(row: Mapping[str, Any]) -> dict[str, Any]:
    """Per-target delivery status including persisted rejection code and error text."""
    payload = _payload_dict(row.get("payload_json"))
    status = str(row.get("status") or "")
    entry: dict[str, Any] = {
        "target": str(row.get("target") or ""),
        "status": status,
        "error_code": row.get("error_code"),
        "attempt_count": row.get("attempt_count"),
    }
    if status == "failed":
        raw_msg = str(
            row.get("error_message")
            or payload.get("last_error_message")
            or ""
        ).strip()
        raw_pcode = str(
            row.get("platform_error_code")
            or row.get("feishu_code")
            or payload.get("last_platform_error_code")
            or ""
        ).strip()
        if not raw_pcode and raw_msg:
            parsed = parse_feishu_rejection_error(raw_msg)
            if parsed.feishu_code:
                raw_pcode = parsed.feishu_code
        if raw_pcode:
            entry["platform_error_code"] = raw_pcode
        if raw_msg:
            entry["error_message"] = sanitize_rejection_error_text(raw_msg)
    return entry


def _success_from_rows(rows: Sequence[Mapping[str, Any]], *, created: bool) -> dict[str, Any]:
    payload = _payload_dict(rows[0].get("payload_json")) if rows else {}
    targets = _snapshot_of(rows)
    status, confirmed = aggregate_report_delivery(rows, targets)
    return {
        "ok": True,
        "action": "submit",
        "quiet": False,
        "report_run_id": str(payload.get("report_run_id") or ""),
        "profile": str(payload.get("profile") or ""),
        "content_kind": str(payload.get("content_kind") or ""),
        "content_sha256": str(payload.get("content_sha256") or ""),
        "execution_id": str(
            payload.get("first_execution_id") or (rows[0].get("execution_id") if rows else "")
        ),
        "delivery_confirmed": confirmed,
        "status": status,
        "targets": targets,
        "results": [_target_status_entry(row) for row in rows],
        "payload": payload,
        "created": created,
    }


def _build_payload(
    *,
    profile: Mapping[str, Any],
    prepared: Mapping[str, Any],
    report_run_id: str,
    execution_id: str,
    owner_user_id: str,
    automation_id: str,
    targets: Sequence[str],
    failure_target_snapshot: Sequence[str] | None = None,
    failure_targets_source: str | None = None,
    coverage_unit_id: str | None = None,
    coverage_unit_version: Any = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "source": REPORT_SOURCE,
        "version": PAYLOAD_VERSION,
        "profile": profile["profile"],
        "report_run_id": report_run_id,
        "content_kind": prepared["content_kind"],
        "content_sha256": prepared["content_sha256"],
        "first_execution_id": execution_id,
        "owner_user_id": owner_user_id,
        "automation_id": automation_id,
        "target_snapshot": list(targets),
        "expected_item_count": prepared["expected_item_count"],
    }
    clean_unit_id = str(coverage_unit_id or "").strip()
    if clean_unit_id:
        payload["coverage_unit_id"] = clean_unit_id
    if coverage_unit_version is not None:
        payload["coverage_unit_version"] = (
            coverage_unit_version.isoformat()
            if hasattr(coverage_unit_version, "isoformat")
            else str(coverage_unit_version)
        )
    resolved_failure_snap = (
        list(failure_target_snapshot)
        if failure_target_snapshot is not None
        else list(profile.get("failure_targets") or [])
    )
    if prepared["content_kind"] == "cards":
        payload["cards"] = prepared["cards"]
        payload["failure_target_snapshot"] = resolved_failure_snap
        if failure_targets_source == FAILURE_TARGETS_SOURCE_OPS_SETTINGS:
            payload["failure_targets_source"] = FAILURE_TARGETS_SOURCE_OPS_SETTINGS
    elif prepared["content_kind"] == "text":
        payload["text"] = prepared["text"]
        payload["failure_target_snapshot"] = resolved_failure_snap
        if failure_targets_source == FAILURE_TARGETS_SOURCE_OPS_SETTINGS:
            payload["failure_targets_source"] = FAILURE_TARGETS_SOURCE_OPS_SETTINGS
    else:
        payload["failure_text"] = prepared["failure_text"]
        if failure_targets_source == FAILURE_TARGETS_SOURCE_OPS_SETTINGS:
            payload["failure_targets_source"] = FAILURE_TARGETS_SOURCE_OPS_SETTINGS
    return payload


def _error(
    action: str,
    code: str,
    message: str,
    *,
    report_run_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": False,
        "action": action,
        "code": code,
        "delivery_confirmed": False,
        "error": message,
    }
    if report_run_id:
        payload["report_run_id"] = report_run_id
    return payload


async def lock_report_execution(
    cur: Any,
    execution_id: str,
    *,
    for_update: bool,
) -> dict[str, Any] | None:
    """Lock the task row, then its execution row, and return both.

    ``for_update`` is the submit path (``FOR UPDATE``). Status uses ``FOR SHARE``.
    Both paths peek the execution's ``automation_id`` without a lock, lock that
    ``automations`` row, then lock the ``automation_executions`` row whose
    automation id still matches. Settlement takes ``FOR NO KEY UPDATE`` on the
    task and then ``FOR UPDATE`` on the execution; this function takes the task
    first so the two wait in one order. Returns None when either row is gone
    or the execution no longer belongs to the locked task.
    """
    await cur.execute(_PEEK_EXECUTION_AUTOMATION_SQL, (execution_id,))
    peeked = await cur.fetchone()
    if not isinstance(peeked, Mapping):
        return None
    automation_id = str(peeked.get("automation_id") or "").strip()
    if not automation_id:
        return None
    await cur.execute(
        _LOCK_AUTOMATION_FOR_UPDATE_SQL if for_update else _LOCK_AUTOMATION_FOR_SHARE_SQL,
        (automation_id,),
    )
    automation = await cur.fetchone()
    if not isinstance(automation, Mapping):
        return None
    await cur.execute(
        _LOCK_EXECUTION_FOR_UPDATE_SQL if for_update else _LOCK_EXECUTION_FOR_SHARE_SQL,
        (execution_id, automation_id),
    )
    execution = await cur.fetchone()
    if not isinstance(execution, Mapping):
        return None
    locked_task = str(automation.get("automation_id") or "").strip()
    locked_execution_task = str(execution.get("automation_id") or "").strip()
    if not locked_task or locked_task != locked_execution_task or locked_task != automation_id:
        return None
    return {
        "automation_execution_id": execution.get("automation_execution_id"),
        "automation_id": locked_execution_task,
        "status": execution.get("status"),
        "completed_age_seconds": execution.get("completed_age_seconds"),
        "conversation_thread_id": execution.get("conversation_thread_id"),
        "conversation_response_id": execution.get("conversation_response_id"),
        "user_id": automation.get("user_id"),
        "workspace_id": automation.get("workspace_id"),
        "name": automation.get("name"),
        "metadata": automation.get("metadata"),
        "delivery_config": automation.get("delivery_config"),
        "scope": automation.get("scope"),
        "notify_storage_mode": automation.get("notify_storage_mode"),
        "notify_enabled": automation.get("notify_enabled"),
        "notify_routes": automation.get("notify_routes"),
        "execution_delivery": (
            execution.get("execution_delivery")
            if "execution_delivery" in execution
            else execution.get("delivery")
        ),
        "execution_delivery_result": (
            execution.get("execution_delivery_result")
            if "execution_delivery_result" in execution
            else execution.get("delivery_result")
        ),
        "coverage_unit_id": execution.get("coverage_unit_id"),
        "coverage_unit_version": execution.get("coverage_unit_version"),
    }


async def _load_report_rows(
    cur: Any,
    *,
    automation_id: str,
    user_id: str,
    report_run_id: str,
    lock: bool,
) -> list[dict[str, Any]]:
    sql = _SELECT_REPORT_ROWS
    if lock:
        sql += " FOR UPDATE"
    await cur.execute(sql, (automation_id, user_id, report_run_id))
    fetched = await cur.fetchall()
    if not isinstance(fetched, list):
        return []
    return [dict(row) for row in fetched if isinstance(row, Mapping)]


async def _load_resent_card_push_rows(
    cur: Any,
    *,
    automation_id: str,
    report_run_id: str,
) -> list[dict[str, Any]]:
    """Rows of a card push that already resent this report run from a chat."""
    await cur.execute(
        """
        SELECT delivery_id::text AS delivery_id,
               execution_id,
               automation_id,
               user_id,
               channel,
               target,
               status,
               error_code,
               attempt_count,
               payload_json
        FROM dalton_notify_deliveries
        WHERE COALESCE(payload_json->>'source', '') = 'card_push'
          AND lower(COALESCE(payload_json->>'origin_automation_id', '')) = lower(%s)
          AND COALESCE(payload_json->>'origin_report_run_id', '') = %s
        ORDER BY target ASC, delivery_id ASC
        """,
        (automation_id, report_run_id),
    )
    fetched = await cur.fetchall()
    if not isinstance(fetched, list):
        return []
    return [dict(r) for r in fetched if isinstance(r, Mapping)]


def _resent_in_chat_result(
    rows: Sequence[Mapping[str, Any]],
    *,
    report_run_id: str,
    profile: str,
    action: str = "submit",
) -> dict[str, Any]:
    """The run's report was already resent from a chat: report that push, send nothing.

    ``content_sha256`` is the push's cards hashed under this report's
    ``profile``, so callers can compare it with the body they meant to send.
    No ``execution_id`` is returned, so the caller does not dispatch; the
    original execution's delivery state is left as it is.
    """
    view = report_status_view(rows)
    payload = view.get("payload") if isinstance(view.get("payload"), Mapping) else {}
    cards = payload.get("cards")
    digest = (
        automation_report_content_sha256(
            profile=profile,
            content_kind="cards",
            cards=cards,
            failure_text=None,
        )
        if isinstance(cards, list) and cards
        else ""
    )
    return {
        "ok": True,
        "action": action,
        "quiet": False,
        "code": "resent_in_chat",
        "report_run_id": report_run_id,
        "profile": profile,
        "push_id": str(rows[0].get("execution_id") or "") if rows else "",
        "content_kind": view.get("content_kind", ""),
        "content_sha256": digest,
        "delivery_confirmed": bool(view.get("delivery_confirmed")),
        "status": view.get("status"),
        "targets": view.get("targets", []),
        "results": view.get("results", []),
        "payload": payload,
        "created": False,
    }


async def _execution_has_other_report(
    cur: Any,
    *,
    execution_id: str,
    report_run_id: str,
) -> bool:
    await cur.execute(
        """
        SELECT 1
        FROM dalton_notify_deliveries
        WHERE execution_id = %s
          AND COALESCE(payload_json->>'source', '') = 'automation_report'
          AND COALESCE(payload_json->>'report_run_id', '') <> %s
        LIMIT 1
        """,
        (execution_id, report_run_id),
    )
    return await cur.fetchone() is not None


async def _insert_rows(
    cur: Any,
    *,
    execution_id: str,
    automation_id: str,
    user_id: str,
    targets: Sequence[str],
    payload: Mapping[str, Any],
) -> None:
    encoded = json.dumps(dict(payload), ensure_ascii=False)
    for target in targets:
        channel = target.split(":", 1)[0].strip().lower()
        await cur.execute(
            """
            INSERT INTO dalton_notify_deliveries (
                delivery_id, execution_id, automation_id, user_id,
                channel, target, status, attempt_count, payload_json
            )
            VALUES (%s::uuid, %s, %s, %s, %s, %s, 'pending', 0, %s::jsonb)
            """,
            (
                str(uuid4()),
                execution_id,
                automation_id,
                user_id,
                channel,
                target,
                encoded,
            ),
        )


def _on_held_conn(conn: Any, kwargs: Mapping[str, Any]) -> dict[str, Any]:
    """Eligibility kwargs whose preference reads join the held transaction.

    The WeChat target and admin lookups keep their own pooled connection: they
    swallow errors, and a failed statement on ``conn`` would abort the report
    transaction.
    """
    from src.dalton.notify.dispatch import (
        _default_notify_admin,
        resolve_active_dalton_weixin_targets,
    )

    return {
        "is_admin_fn": _default_notify_admin,
        **kwargs,
        "conn": conn,
        "resolve_active_weixin_targets_fn": resolve_active_dalton_weixin_targets,
    }


async def _authorize_all_targets(
    cur: Any,
    conn: Any,
    *,
    owner_user_id: str,
    automation: Mapping[str, Any],
    profile: Mapping[str, Any],
    content_kind: str,
    include_chat_targets: bool | None = None,
    ops_failure_targets: Sequence[str] | None = None,
    failure_targets_source: str | None = None,
    resolve_enabled_fn: Callable[[str | None], Awaitable[bool]] | None,
    resolve_overrides_fn: Callable[[str | None], Awaitable[dict[str, bool]]] | None,
    resolve_targets_fn: Callable[[str | None], Awaitable[list[str]]] | None,
    resolve_routes_fn: Callable[[str | None], Awaitable[dict[str, list[str]]]] | None,
    is_admin_fn: Callable[[str | None], Awaitable[bool]] | None,
) -> tuple[list[str] | None, str | None]:
    """Require the whole outcome route. A partial route stores no rows."""
    from src.dalton.database.channel_gateway import _verify_group_target_deliverable
    from src.dalton.database.data_task_notifications import _parse_requested_notify_target
    from src.dalton.notify.dispatch import evaluate_user_notify_eligibility

    if (
        content_kind == "failure_text"
        and failure_targets_source == FAILURE_TARGETS_SOURCE_OPS_SETTINGS
    ):
        intended_ops = list(ops_failure_targets or [])
        if not intended_ops:
            return None, "no_authorized_target"
        for target in intended_ops:
            if _parse_requested_notify_target(target) is None:
                return None, "profile_invalid"
            if not is_channel_target_enabled(target):
                return None, "no_authorized_target"
        return intended_ops, None

    intended = _outcome_targets(profile, content_kind)
    if not intended:
        return None, "no_authorized_target"
    from src.dalton.database import channel_gateway as channel_gateway_db

    kwargs: dict[str, Any] = {}
    if include_chat_targets is not None:
        kwargs["include_chat_targets"] = include_chat_targets
    if resolve_enabled_fn is not None:
        kwargs["resolve_enabled_fn"] = resolve_enabled_fn
    if resolve_overrides_fn is not None:
        kwargs["resolve_overrides_fn"] = resolve_overrides_fn
    if resolve_targets_fn is not None:
        kwargs["resolve_targets_fn"] = resolve_targets_fn
    if resolve_routes_fn is not None:
        kwargs["resolve_routes_fn"] = resolve_routes_fn
    if is_admin_fn is not None:
        kwargs["is_admin_fn"] = is_admin_fn
    # One tier lookup, passed on so the group helper does not look it up again.
    user_tier = await channel_gateway_db.get_user_tier(owner_user_id)
    allowed, reason, effective = await evaluate_user_notify_eligibility(
        owner_user_id,
        automation,
        **_on_held_conn(conn, kwargs),
    )
    if not allowed:
        if reason == "target_removed":
            return None, "no_authorized_target"
        return None, reason or "toggle_off"
    effective_set = {str(item).strip() for item in effective}
    if any(target not in effective_set for target in intended):
        return None, "no_authorized_target"
    for target in intended:
        parsed = _parse_requested_notify_target(target)
        if parsed is None:
            return None, "profile_invalid"
        platform, kind, ident = parsed
        if kind == "group" and include_chat_targets is False:
            return None, "unit_managed_dm_only"
        if is_company_system_user(owner_user_id):
            # A company task has no channel accounts of its own: its
            # admin-set task-row route (checked above) is the grant, as
            # for its completion notices.
            continue
        if kind == "group":
            ok_group, _group_err, _name = await _verify_group_target_deliverable(
                cur,
                user_id=owner_user_id,
                user_tier=user_tier,
                platform=platform,
                chat_address=f"{platform}:{ident}",
                conn=conn,
            )
            if not ok_group:
                return None, "target_revoked"
            continue
        bound = await _fetch_bound_dm_platform_user_id_in_tx(
            cur, owner_user_id=owner_user_id, platform=platform
        )
        if not bound or bound != ident:
            return None, "target_revoked"
    return list(intended), None


def native_items_from_report_payload(
    payload: Mapping[str, Any],
    *,
    target: str | None = None,
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Return ordered native items copied from a saved report payload.

    Cards stay in stored order and carry no images and no artifact; their item
    kind comes from ``target``'s registered card sender (``invalid_target``
    when no channel registers one, or when it is not the report card sender).
    A text report and a failure text are each one text item. The digest is
    not rebuilt from jsonb.
    """
    if not is_automation_report_payload(payload):
        return None, "payload_invalid"
    if not str(payload.get("content_sha256") or "").strip():
        return None, "payload_invalid"
    expected = payload.get("expected_item_count")
    if isinstance(expected, bool) or not isinstance(expected, int) or expected <= 0:
        return None, "payload_invalid"
    kind = payload.get("content_kind")
    if kind == "cards":
        cards = payload.get("cards")
        if not isinstance(cards, list) or not cards or expected != len(cards):
            return None, "payload_invalid"
        # The channel switch is enforced at delivery, not here.
        sender = _report_card_sender_for(target) if target else None
        if sender is None:
            return None, "invalid_target"
        items: list[dict[str, Any]] = []
        for index, card in enumerate(cards):
            if not isinstance(card, Mapping):
                return None, "payload_invalid"
            items.append(
                {
                    "item_index": index,
                    "kind": sender.card_item_kind,
                    "card": deepcopy(dict(card)),
                    "images": [],
                }
            )
        return items, None
    if kind == "failure_text":
        text = payload.get("failure_text")
        if not isinstance(text, str) or not text or expected != 1:
            return None, "payload_invalid"
        return [{"item_index": 0, "kind": "text", "text": text}], None
    if kind == "text":
        body = payload.get("text")
        if not isinstance(body, str) or not body or expected != 1:
            return None, "payload_invalid"
        return [{"item_index": 0, "kind": "text", "text": body}], None
    return None, "payload_invalid"


def native_items_from_failure_alert_payload(
    payload: Mapping[str, Any],
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Return the one text item for a saved failure notice.

    The original report converter stays limited to ``automation_report``.
    This notice has no cards.
    """
    if not is_failure_alert_payload(payload):
        return None, "payload_invalid"
    if str(payload.get("content_kind") or "") != "failure_text":
        return None, "payload_invalid"
    if "cards" in payload and payload.get("cards") not in (None,):
        return None, "payload_invalid"
    text = payload.get("failure_text")
    if not isinstance(text, str) or not text.strip():
        return None, "payload_invalid"
    expected = payload.get("expected_item_count")
    if isinstance(expected, bool) or not isinstance(expected, int) or expected != 1:
        return None, "payload_invalid"
    if not str(payload.get("content_sha256") or "").strip():
        return None, "payload_invalid"
    if not str(payload.get("original_execution_id") or "").strip():
        return None, "payload_invalid"
    if not str(payload.get("original_content_sha256") or "").strip():
        return None, "payload_invalid"
    return [{"item_index": 0, "kind": "text", "text": text}], None


def saved_report_target_still_configured(
    automation: Any,
    payload: Mapping[str, Any],
    target: str,
    *,
    ops_notify_targets: Sequence[str] | None = None,
) -> tuple[bool, str]:
    """Return whether ``target`` is still on the task's current report profile.

    A removed or replaced route is not a reason to choose another recipient.
    The saved snapshot is left unchanged.
    """
    cleaned = str(target or "").strip()
    if not is_automation_report_payload(payload) or not cleaned:
        return False, "payload_invalid"
    if not automation_has_validated_report_profile(automation):
        return False, "profile_invalid"
    parsed, err = parse_report_profile(
        automation.get("metadata") if isinstance(automation, Mapping) else None
    )
    if err or parsed is None:
        return False, "profile_invalid"
    if str(parsed.get("profile") or "") != str(payload.get("profile") or ""):
        return False, "profile_invalid"
    snapshot = payload.get("target_snapshot")
    if not isinstance(snapshot, list) or cleaned not in snapshot:
        return False, "target_removed"
    kind = str(payload.get("content_kind") or "")
    if (
        kind == "failure_text"
        and payload.get("failure_targets_source") == FAILURE_TARGETS_SOURCE_OPS_SETTINGS
    ):
        # Deliver strictly by the enqueued target_snapshot (already verified above);
        # do not re-filter against current global ops settings at claim time.
        return True, ""
    intended = _outcome_targets(parsed, kind)
    if intended is None or cleaned not in intended:
        return False, "target_removed"
    return True, ""


def report_status_view(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Saved-row view. Confirmed only when every snapshot target is sent."""
    if not rows:
        return {
            "ok": False,
            "code": "not_found",
            "delivery_confirmed": False,
            "status": "pending",
            "targets": [],
            "results": [],
        }
    payload = _payload_dict(rows[0].get("payload_json"))
    targets = _snapshot_of(rows)
    status, confirmed = aggregate_report_delivery(rows, targets)
    return {
        "ok": True,
        "execution_id": str(
            payload.get("first_execution_id") or rows[0].get("execution_id") or ""
        ),
        "report_run_id": str(payload.get("report_run_id") or ""),
        "profile": str(payload.get("profile") or ""),
        "content_kind": str(payload.get("content_kind") or ""),
        "content_sha256": str(payload.get("content_sha256") or ""),
        "delivery_confirmed": confirmed,
        "status": status,
        "targets": targets,
        "payload": payload,
        "results": [_target_status_entry(row) for row in rows],
    }


async def load_execution_report_rows(
    execution_id: str,
    *,
    conn: Any = None,
) -> list[dict[str, Any]]:
    """Return saved report rows for one original execution, or an empty list."""
    exec_id = str(execution_id or "").strip()
    if not exec_id:
        return []
    async with get_db_connection(conn) as owned:
        async with owned.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT delivery_id::text AS delivery_id,
                       execution_id,
                       automation_id,
                       user_id,
                       channel,
                       target,
                       status,
                       error_code,
                       attempt_count,
                       payload_json
                FROM dalton_notify_deliveries
                WHERE lower(execution_id) = lower(%s)
                  AND COALESCE(payload_json->>'source', '') = 'automation_report'
                ORDER BY target ASC, delivery_id ASC
                """,
                (exec_id,),
            )
            fetched = await cur.fetchall()
    if not isinstance(fetched, list):
        return []
    return [dict(row) for row in fetched if isinstance(row, Mapping)]


async def load_execution_failure_alert_rows(
    execution_id: str,
    *,
    conn: Any = None,
) -> list[dict[str, Any]]:
    """Return saved failure-notice rows for one execution, or an empty list."""
    exec_id = str(execution_id or "").strip()
    if not exec_id:
        return []
    async with get_db_connection(conn) as owned:
        async with owned.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT delivery_id::text AS delivery_id,
                       execution_id,
                       automation_id,
                       user_id,
                       channel,
                       target,
                       status,
                       error_code,
                       attempt_count,
                       payload_json
                FROM dalton_notify_deliveries
                WHERE lower(execution_id) = lower(%s)
                  AND COALESCE(payload_json->>'source', '') = 'automation_report_failure_alert'
                ORDER BY target ASC, delivery_id ASC
                """,
                (exec_id,),
            )
            fetched = await cur.fetchall()
    if not isinstance(fetched, list):
        return []
    return [dict(row) for row in fetched if isinstance(row, Mapping)]


class _FailureAlertConflict(Exception):
    """An existing delivery row is not this card batch's failure notice."""


def _alert_result(
    code: str,
    *,
    ok: bool,
    created: bool = False,
    targets: Sequence[str] = (),
) -> dict[str, Any]:
    return {
        "ok": ok,
        "code": code,
        "created": created,
        "targets": list(targets),
    }


def _failure_alert_payload_matches_single(
    stored: Mapping[str, Any],
    expected: Mapping[str, Any],
) -> bool:
    if stored.get("source") != FAILURE_ALERT_SOURCE:
        return False
    for key in (
        "original_report_run_id",
        "original_content_sha256",
        "content_sha256",
        "failure_text",
        "content_kind",
        "owner_user_id",
        "profile",
    ):
        if stored.get(key) != expected.get(key):
            return False
    if str(stored.get("original_execution_id") or "").lower() != str(
        expected.get("original_execution_id") or ""
    ).lower():
        return False
    if str(stored.get("first_execution_id") or "").lower() != str(
        expected.get("first_execution_id") or ""
    ).lower():
        return False
    if str(stored.get("automation_id") or "").lower() != str(
        expected.get("automation_id") or ""
    ).lower():
        return False
    return list(stored.get("target_snapshot") or []) == list(
        expected.get("target_snapshot") or []
    )


def _failure_alert_payload_matches(
    stored: Mapping[str, Any],
    expected: Mapping[str, Any],
    *,
    legacy_expected: Mapping[str, Any] | None = None,
) -> bool:
    """True when ``stored`` is the same notice, ignoring later reconcile stamps.

    Also matches an existing pre-upgrade alert whose text equals ``legacy_expected``
    (before persisted channel rejection reasons were appended).
    """
    if _failure_alert_payload_matches_single(stored, expected):
        return True
    if legacy_expected is not None and _failure_alert_payload_matches_single(
        stored, legacy_expected
    ):
        return True
    return False


class _ReconcileLockSetChanged(Exception):
    """The delivery rows changed while their reconcile locks were being taken."""


def _delivery_dicts(fetched: Any) -> list[dict[str, Any]]:
    if not isinstance(fetched, list):
        return []
    return [dict(row) for row in fetched if isinstance(row, Mapping)]


def _reconcile_lock_name(execution_id: str, channel: str, target: str) -> str | None:
    """Return the reconciler's advisory name, or None when the execution is not a UUID.

    This is the same name ``reconcile_single_data_task_delivery_row`` takes before
    it updates the outer row: ``dalton_reconcile:{normalized execution}:{channel}:{target}``.
    """
    from src.dalton.data_jobs.notification_payloads import (
        DataTaskArtifactError,
        normalize_run_uuid,
    )

    try:
        normalized = normalize_run_uuid(execution_id)
    except DataTaskArtifactError:
        return None
    cleaned_channel = str(channel or "").strip().lower()
    cleaned_target = str(target or "").strip()
    if not cleaned_channel or not cleaned_target:
        return None
    return f"dalton_reconcile:{normalized}:{cleaned_channel}:{cleaned_target}"


def _reconcile_lock_names(rows: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    names: set[str] = set()
    for row in rows:
        name = _reconcile_lock_name(
            str(row.get("execution_id") or ""),
            str(row.get("channel") or ""),
            str(row.get("target") or ""),
        )
        if name:
            names.add(name)
    return tuple(sorted(names))


def _reconcile_lock_names_including_failure_targets(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[str, ...]:
    """Row locks plus the frozen failure recipients those rows may insert."""
    names = set(_reconcile_lock_names(rows))
    for row in rows:
        snapshot = failure_target_snapshot_of(_payload_dict(row.get("payload_json")))
        if not snapshot:
            continue
        execution_id = str(row.get("execution_id") or "")
        for target in snapshot:
            base_channel = target.split(":", 1)[0].strip().lower()
            for lock_ch in (base_channel, f"{base_channel}:failure_alert"):
                name = _reconcile_lock_name(
                    execution_id,
                    lock_ch,
                    target,
                )
                if name:
                    names.add(name)
    return tuple(sorted(names))


async def _acquire_reconcile_locks(cur: Any, names: Sequence[str]) -> None:
    for name in names:
        await cur.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))",
            (name,),
        )


async def _lock_after_reconcile_advisories(
    cur: Any,
    *,
    preview_sql: str,
    locked_sql: str,
    params: tuple[Any, ...],
    lock_names_fn: Callable[[Sequence[Mapping[str, Any]]], tuple[str, ...]] | None = None,
) -> list[dict[str, Any]]:
    """Take reconcile advisories in sorted order, then lock the outer rows.

    The reconciler takes ``dalton_reconcile:...`` and only then updates
    ``dalton_notify_deliveries``. Callers that already hold the outer row and
    then enter the reconciler deadlock with it. A savepoint releases both locks
    when the row set changes so the retry takes the expanded set first.
    """
    derive = lock_names_fn or _reconcile_lock_names
    for _attempt in range(_RECONCILE_LOCK_ATTEMPTS):
        await cur.execute("SAVEPOINT dalton_reconcile_order")
        try:
            await cur.execute(preview_sql, params)
            preview = _delivery_dicts(await cur.fetchall())
            row_names = _reconcile_lock_names(preview)
            await _acquire_reconcile_locks(
                cur,
                tuple(sorted(set(row_names) | set(derive(preview)))),
            )
            await cur.execute(locked_sql, params)
            locked = _delivery_dicts(await cur.fetchall())
            if _reconcile_lock_names(locked) != row_names:
                raise _ReconcileLockSetChanged()
        except _ReconcileLockSetChanged:
            await cur.execute("ROLLBACK TO SAVEPOINT dalton_reconcile_order")
            await cur.execute("RELEASE SAVEPOINT dalton_reconcile_order")
            continue
        else:
            await cur.execute("RELEASE SAVEPOINT dalton_reconcile_order")
            return locked
    raise _ReconcileLockSetChanged()


_EXECUTION_DELIVERY_SQL = """
SELECT delivery_id::text AS delivery_id,
       execution_id,
       automation_id,
       user_id,
       channel,
       target,
       status,
       error_code,
       attempt_count,
       payload_json
FROM dalton_notify_deliveries
WHERE lower(execution_id) = lower(%s)
ORDER BY target ASC, delivery_id ASC
"""


async def _lock_execution_delivery_rows(
    cur: Any,
    execution_id: str,
) -> list[dict[str, Any]]:
    return await _lock_after_reconcile_advisories(
        cur,
        preview_sql=_EXECUTION_DELIVERY_SQL,
        locked_sql=_EXECUTION_DELIVERY_SQL + " FOR UPDATE",
        params=(execution_id,),
        lock_names_fn=_reconcile_lock_names_including_failure_targets,
    )


def _report_rows_of(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    selected: list[dict[str, Any]] = []
    for row in rows:
        if is_automation_report_payload(_payload_dict(row.get("payload_json"))):
            selected.append(dict(row))
    return selected


def _canonical_channel_target_address(channel: str, target: str) -> str | None:
    """Derive ``dalton_channel_deliveries.target_address`` for a report target."""
    ch = str(channel or "").strip().lower()
    parts = str(target or "").strip().split(":", 2)
    if len(parts) != 3 or parts[0].strip().lower() != ch:
        return None
    kind = parts[1].strip().lower()
    ident = parts[2].strip()
    if not ident:
        return None
    if kind in {"chat", "channel"}:
        return f"{ch}:{ident}"
    if kind == "user":
        return f"{ch}:@me"
    return None


async def _attach_failed_delivery_details(
    cur: Any,
    rows: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Populate missing failure details on failed rows from ``dalton_channel_deliveries``."""
    failed_indices: list[int] = []
    for idx, row in enumerate(rows):
        if str(row.get("status") or "").strip().lower() != "failed":
            continue
        payload = _payload_dict(row.get("payload_json"))
        has_msg = bool(
            str(row.get("error_message") or payload.get("last_error_message") or "").strip()
        )
        if not has_msg:
            failed_indices.append(idx)
    if not failed_indices:
        return [dict(row) for row in rows]
    try:
        failed_rows = [rows[idx] for idx in failed_indices]
        enriched_failed = await _enrich_terminal_rows_with_channel_errors(cur, failed_rows)
        out = [dict(row) for row in rows]
        for idx, enriched in zip(failed_indices, enriched_failed):
            out[idx] = enriched
        return out
    except Exception:
        logger.debug("Failed to read channel delivery rejection details", exc_info=True)
        return [dict(row) for row in rows]


async def _enrich_terminal_rows_with_channel_errors(
    cur: Any,
    terminal_rows: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Attach persisted ``dalton_channel_deliveries.error_message`` to terminal rows."""
    from src.dalton.data_jobs.notification_payloads import (
        DataTaskArtifactError,
        normalize_run_uuid,
    )

    enriched: list[dict[str, Any]] = []
    for row in terminal_rows:
        copied = dict(row)
        if str(copied.get("error_message") or "").strip():
            enriched.append(copied)
            continue
        exec_id = str(copied.get("execution_id") or "").strip()
        channel = str(copied.get("channel") or "").strip().lower()
        target = str(copied.get("target") or "").strip()
        if not (exec_id and channel and target):
            enriched.append(copied)
            continue
        try:
            norm_run_id = normalize_run_uuid(exec_id)
        except DataTaskArtifactError:
            enriched.append(copied)
            continue
        payload = _payload_dict(copied.get("payload_json"))
        persisted_keys = payload.get("reconcile_delivery_keys")
        delivery_keys = (
            [str(k).strip() for k in persisted_keys if isinstance(k, str) and str(k).strip()]
            if isinstance(persisted_keys, list)
            else []
        )
        fetched: Any = None
        if delivery_keys:
            await cur.execute(
                """
                SELECT error_message
                FROM dalton_channel_deliveries
                WHERE delivery_key = ANY(%s)
                  AND kind = 'data_task'
                  AND run_id = %s
                  AND status = 'failed'
                  AND COALESCE(error_message, '') <> ''
                ORDER BY delivery_key ASC
                LIMIT 1
                """,
                (delivery_keys, norm_run_id),
            )
            fetched = await cur.fetchone()
        else:
            canonical_target = _canonical_channel_target_address(channel, target)
            if canonical_target:
                await cur.execute(
                    """
                    SELECT error_message
                    FROM dalton_channel_deliveries
                    WHERE kind = 'data_task'
                      AND run_id = %s
                      AND platform = %s
                      AND target_address = %s
                      AND status = 'failed'
                      AND COALESCE(error_message, '') <> ''
                    ORDER BY delivery_key ASC
                    LIMIT 1
                    """,
                    (norm_run_id, channel, canonical_target),
                )
                fetched = await cur.fetchone()
        if isinstance(fetched, Mapping):
            err_msg = str(fetched.get("error_message") or "").strip()
            if err_msg:
                copied["error_message"] = err_msg
        enriched.append(copied)
    return enriched


async def _ensure_report_failure_alert_locked(
    cur: Any,
    owned: Any,
    *,
    execution_id: str,
    max_attempts: int,
    reconcile_row_fn: Callable[..., Awaitable[Any]] | None,
) -> dict[str, Any]:
    locked = await lock_report_execution(cur, execution_id, for_update=True)
    if locked is None:
        return _alert_result("not_found", ok=False)
    rows = await _lock_execution_delivery_rows(cur, execution_id)
    report_rows = _report_rows_of(rows)
    if not report_rows:
        return _alert_result("not_found", ok=False)
    kinds = {
        str(_payload_dict(row.get("payload_json")).get("content_kind") or "")
        for row in report_rows
    }
    # Text bodies use the same once-only definite-failure notice as cards.
    # failure_text and mixed batches stay on not_cards.
    if kinds not in ({"cards"}, {"text"}):
        return _alert_result("not_cards", ok=True)
    report_payload = _payload_dict(report_rows[0].get("payload_json"))
    snapshot = failure_target_snapshot_of(report_payload)
    if snapshot is None or any(
        failure_target_snapshot_of(_payload_dict(row.get("payload_json"))) != snapshot
        for row in report_rows
    ):
        return _alert_result("failure_snapshot_missing", ok=True)
    if not snapshot:
        logger.info(
            "report_failure_alert_silenced source=%s execution_id=%s automation_id=%s",
            str(report_payload.get("failure_targets_source") or FAILURE_TARGETS_SOURCE_PROFILE),
            execution_id,
            str(report_payload.get("automation_id") or ""),
        )
        return _alert_result("no_failure_targets", ok=True)

    reconciler = reconcile_row_fn
    if reconciler is None:
        from src.dalton.database.data_task_notifications import (
            reconcile_single_data_task_delivery_row,
        )

        reconciler = reconcile_single_data_task_delivery_row
    for row in report_rows:
        await reconciler(
            row,
            conn=owned,
            allow_retry_candidate_statuses=True,
        )

    rows = await _lock_execution_delivery_rows(cur, execution_id)
    report_rows = _report_rows_of(rows)
    if not report_rows:
        return _alert_result("not_found", ok=False)
    terminal = [
        row
        for row in report_rows
        if card_delivery_is_terminal(row, max_attempts=max_attempts)
    ]
    if not terminal:
        return _alert_result("not_terminal", ok=True, targets=snapshot)
    digests = {
        str(_payload_dict(row.get("payload_json")).get("content_sha256") or "")
        for row in report_rows
    }
    run_ids = {
        str(_payload_dict(row.get("payload_json")).get("report_run_id") or "")
        for row in report_rows
    }
    if len(digests) != 1 or len(run_ids) != 1 or "" in digests or "" in run_ids:
        raise _FailureAlertConflict()
    report_payload = _payload_dict(report_rows[0].get("payload_json"))
    stored_execution = str(report_rows[0].get("execution_id") or "").strip()
    if (
        not stored_execution
        or str(report_payload.get("first_execution_id") or "").lower()
        != stored_execution.lower()
        or str(report_payload.get("owner_user_id") or "")
        != str(locked.get("user_id") or "")
        or str(report_payload.get("automation_id") or "").lower()
        != str(locked.get("automation_id") or "").lower()
    ):
        raise _FailureAlertConflict()
    # Failure alerts occupy their own delivery key (channel = "<platform>:failure_alert")
    # so a failure recipient that overlaps a report delivery target still receives the
    # failure text without colliding with the report body row.
    alert_targets = list(snapshot)
    enriched_terminal = await _enrich_terminal_rows_with_channel_errors(cur, terminal)
    expected = build_failure_alert_payload(
        report_payload=report_payload,
        execution_id=stored_execution,
        terminal_rows=enriched_terminal,
        failure_targets=alert_targets,
    )
    legacy_expected = build_failure_alert_payload(
        report_payload=report_payload,
        execution_id=stored_execution,
        terminal_rows=terminal,
        failure_targets=alert_targets,
    )
    existing_alert_rows = [
        row
        for row in rows
        if is_failure_alert_payload(_payload_dict(row.get("payload_json")))
    ]
    by_target = {str(row.get("target") or "").strip(): row for row in existing_alert_rows}
    for target in alert_targets:
        existing = by_target.get(target)
        if existing is None:
            continue
        if not _failure_alert_payload_matches(
            _payload_dict(existing.get("payload_json")),
            expected,
            legacy_expected=legacy_expected,
        ):
            raise _FailureAlertConflict()
    encoded = json.dumps(expected, ensure_ascii=False)
    created = False
    owner_user_id = str(report_rows[0].get("user_id") or "")
    automation_id = str(report_rows[0].get("automation_id") or "")
    for target in alert_targets:
        if target in by_target:
            continue
        base_channel = target.split(":", 1)[0].strip().lower()
        alert_channel = f"{base_channel}:failure_alert"
        await cur.execute(
            """
            INSERT INTO dalton_notify_deliveries (
                delivery_id, execution_id, automation_id, user_id,
                channel, target, status, attempt_count, payload_json
            )
            VALUES (%s::uuid, %s, %s, %s, %s, %s, 'pending', 0, %s::jsonb)
            ON CONFLICT (execution_id, channel, target) DO NOTHING
            RETURNING delivery_id::text AS delivery_id
            """,
            (
                str(uuid4()),
                stored_execution,
                automation_id,
                owner_user_id,
                alert_channel,
                target,
                encoded,
            ),
        )
        if await cur.fetchone() is not None:
            created = True
    refreshed = await _lock_execution_delivery_rows(cur, execution_id)
    refreshed_alerts = [
        row
        for row in refreshed
        if is_failure_alert_payload(_payload_dict(row.get("payload_json")))
    ]
    for target in alert_targets:
        matched = [
            row
            for row in refreshed_alerts
            if str(row.get("target") or "").strip() == target
        ]
        if len(matched) != 1 or not _failure_alert_payload_matches(
            _payload_dict(matched[0].get("payload_json")),
            expected,
            legacy_expected=legacy_expected,
        ):
            raise _FailureAlertConflict()
    return _alert_result(
        "created" if created else "exists",
        ok=True,
        created=created,
        targets=alert_targets,
    )


async def ensure_report_failure_alert(
    execution_id: str,
    *,
    max_attempts: int = 3,
    conn: Any = None,
    reconcile_row_fn: Callable[..., Awaitable[Any]] | None = None,
) -> dict[str, Any]:
    """Insert one failure notice after a saved card batch or text body fails.

    Locks the task, then the execution, then the reconcile advisories for the
    saved rows and frozen failure recipients, and only then the delivery rows.
    Re-reads the saved rows after reconciliation and inserts only the frozen
    failure recipients. A different saved body on the same recipient rolls the
    insert back. Uncertain rows and permission skips do not qualify. A text
    body follows the same definite-failure, once-only rule as cards. A failure
    recipient that already holds this report body is skipped and logged as
    ``failure_target_is_delivery_target``; the other recipients are still sent
    once. Cards use the same rule.
    """
    exec_id = str(execution_id or "").strip()
    if not exec_id:
        return _alert_result("not_found", ok=False)
    try:
        async with get_db_connection(conn) as owned:
            async with owned.transaction():
                async with owned.cursor(row_factory=dict_row) as cur:
                    return await _ensure_report_failure_alert_locked(
                        cur,
                        owned,
                        execution_id=exec_id,
                        max_attempts=max(1, int(max_attempts)),
                        reconcile_row_fn=reconcile_row_fn,
                    )
    except (_FailureAlertConflict, _ReconcileLockSetChanged):
        logger.warning(
            "Report failure alert conflict for execution_id=%s",
            exec_id,
        )
        return _alert_result("failure_alert_conflict", ok=False)


async def failure_alert_still_required(
    execution_id: str,
    *,
    max_attempts: int = 3,
    conn: Any = None,
    reconcile_row_fn: Callable[..., Awaitable[Any]] | None = None,
    mark_fn: Callable[..., Awaitable[Any]] | None = None,
) -> bool:
    """Reconcile the original cards or text and decide whether the notice may be sent.

    A late native confirmation that leaves no terminal target marks an
    unsent notice ``skipped`` / ``report_recovered``. A notice that already
    left pending or failed keeps its real status. Some remaining terminal
    targets still allow the frozen text to send. Already-sent rows do not.
    """
    exec_id = str(execution_id or "").strip()
    if not exec_id:
        return False
    reconciler = reconcile_row_fn
    if reconciler is None:
        from src.dalton.database.data_task_notifications import (
            reconcile_single_data_task_delivery_row,
        )

        reconciler = reconcile_single_data_task_delivery_row
    rows = await load_execution_report_rows(exec_id, conn=conn)
    for row in rows:
        await reconciler(
            row,
            conn=conn,
            allow_retry_candidate_statuses=True,
        )
    rows = await load_execution_report_rows(exec_id, conn=conn)
    bounded = max(1, int(max_attempts))
    terminal = [
        row
        for row in rows
        if str(_payload_dict(row.get("payload_json")).get("content_kind") or "")
        in {"cards", "text"}
        and card_delivery_is_terminal(row, max_attempts=bounded)
    ]
    if terminal:
        return True
    alerts = await load_execution_failure_alert_rows(exec_id, conn=conn)
    if not alerts:
        return False
    if mark_fn is None:
        from src.dalton.notify.dispatch import mark_target_delivery

        marker = mark_target_delivery
    else:
        marker = mark_fn
    for row in alerts:
        status = str(row.get("status") or "").strip().lower()
        if status not in {"pending", "failed"}:
            continue
        channel = str(row.get("channel") or "").strip().lower()
        target = str(row.get("target") or "").strip()
        row_execution = str(row.get("execution_id") or exec_id).strip()
        if not channel or not target or not row_execution:
            continue
        await marker(
            row_execution,
            channel,
            target,
            status="skipped",
            error_code="report_recovered",
            expected_status=("pending", "failed"),
        )
    return False


async def read_execution_report_confirmed(
    execution_id: str,
    *,
    conn: Any = None,
) -> bool:
    """True only when this execution's saved report is fully sent.

    A missing batch, including a quiet no-change report that stored nothing,
    is not sent. Rows from another execution are not read.
    """
    rows = await load_execution_report_rows(execution_id, conn=conn)
    if not rows:
        return False
    return bool(report_status_view(rows).get("delivery_confirmed"))


async def lock_saved_report_automation(cur: Any, execution_id: str) -> bool:
    """Share-lock the task row when this execution saved a report.

    Callers take this lock before the outer-identity advisory lock. The
    execution row is not locked: a settled run can still be delivered.
    Returns False when the execution has no saved report or failure notice.
    """
    exec_id = str(execution_id or "").strip()
    if not exec_id:
        return False
    await cur.execute(
        """
        SELECT DISTINCT automation_id
        FROM dalton_notify_deliveries
        WHERE lower(execution_id) = lower(%s)
          AND COALESCE(payload_json->>'source', '') IN (
              'automation_report',
              'automation_report_failure_alert'
          )
        """,
        (exec_id,),
    )
    fetched = await cur.fetchall()
    if not isinstance(fetched, list):
        return False
    automation_ids = sorted(
        {
            str(row.get("automation_id") or "").strip()
            for row in fetched
            if isinstance(row, Mapping)
            and _UUID_RE.fullmatch(str(row.get("automation_id") or "").strip())
        }
    )
    for automation_id in automation_ids:
        await cur.execute(_LOCK_AUTOMATION_FOR_SHARE_SQL, (automation_id,))
    return bool(automation_ids)


def _deny_report(
    *,
    status: str,
    code: str,
    message: str,
) -> dict[str, Any]:
    return {
        "scope": "report",
        "allowed": False,
        "deny_status": status,
        "deny_code": code,
        "deny_message": message,
    }


def _resolver_kwargs(
    *,
    resolve_enabled_fn: Callable[[str | None], Awaitable[bool]] | None,
    resolve_overrides_fn: Callable[[str | None], Awaitable[dict[str, bool]]] | None,
    resolve_targets_fn: Callable[[str | None], Awaitable[list[str]]] | None,
    resolve_routes_fn: Callable[[str | None], Awaitable[dict[str, list[str]]]] | None,
    is_admin_fn: Callable[[str | None], Awaitable[bool]] | None,
) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    if resolve_enabled_fn is not None:
        kwargs["resolve_enabled_fn"] = resolve_enabled_fn
    if resolve_overrides_fn is not None:
        kwargs["resolve_overrides_fn"] = resolve_overrides_fn
    if resolve_targets_fn is not None:
        kwargs["resolve_targets_fn"] = resolve_targets_fn
    if resolve_routes_fn is not None:
        kwargs["resolve_routes_fn"] = resolve_routes_fn
    if is_admin_fn is not None:
        kwargs["is_admin_fn"] = is_admin_fn
    return kwargs


async def _native_card_ledger_state(cur: Any, row: Mapping[str, Any]) -> str:
    """Return ``sent``, ``unresolved``, or ``open`` from the native item ledger.

    ``open`` means the ledger neither confirms every item sent nor shows an
    unresolved item. The caller then keeps the outer row's own terminal state.
    Identity resolution is the reconciler's, so a stale outer failure cannot
    hide a native ``sent`` row.
    """
    from src.dalton.data_jobs.notification_payloads import (
        DataTaskArtifactError,
        normalize_run_uuid,
    )
    from src.dalton.database.data_task_notifications import (
        _derive_expected_item_count_from_persisted_payload,
        _parse_requested_notify_target,
        _resolve_reconcile_recipient_identity,
    )

    payload = _payload_dict(row.get("payload_json"))
    execution_id = str(row.get("execution_id") or "").strip()
    owner_user_id = str(row.get("user_id") or "").strip()
    channel = str(row.get("channel") or "").strip().lower()
    target = str(row.get("target") or "").strip()
    if not (execution_id and owner_user_id and channel and target):
        return "open"
    try:
        norm_run_id = normalize_run_uuid(execution_id)
    except DataTaskArtifactError:
        return "open"
    parsed = _parse_requested_notify_target(target)
    if parsed is None:
        return "open"
    platform, target_kind, raw_ident = parsed
    if platform != channel:
        return "open"
    expected_count = _derive_expected_item_count_from_persisted_payload(payload)
    if expected_count is None or expected_count <= 0:
        return "open"
    resolved = await _resolve_reconcile_recipient_identity(
        cur,
        norm_run_id=norm_run_id,
        owner_user_id=owner_user_id,
        platform=platform,
        target_kind=target_kind,
        raw_ident=raw_ident,
        expected_count=expected_count,
        payload=payload,
    )
    if resolved is None:
        return "open"
    canonical_target_address, _recipient_id, expected_keys = resolved
    await cur.execute(
        """
        SELECT delivery_key, status, error_code
        FROM dalton_channel_deliveries
        WHERE delivery_key = ANY(%s)
          AND kind = 'data_task'
          AND run_id = %s
          AND user_id = %s
          AND platform = %s
          AND target_address = %s
        """,
        (
            expected_keys,
            norm_run_id,
            owner_user_id,
            platform,
            canonical_target_address,
        ),
    )
    fetched = await cur.fetchall()
    by_key = {
        str(item.get("delivery_key") or ""): item
        for item in fetched
        if isinstance(item, Mapping)
    }
    saw_unresolved = False
    for key in expected_keys:
        item = by_key.get(key)
        if not isinstance(item, Mapping):
            continue
        status = str(item.get("status") or "").strip().lower()
        code = str(item.get("error_code") or "").strip().lower()
        if status in _UNRESOLVED_NATIVE_ITEM_STATUSES or (
            status != "sent" and code in UNCERTAIN_NOTIFY_ERROR_CODES
        ):
            saw_unresolved = True
    if saw_unresolved:
        return "unresolved"
    if len(by_key) == expected_count and all(
        str((by_key.get(key) or {}).get("status") or "").strip().lower() == "sent"
        for key in expected_keys
    ):
        return "sent"
    return "open"


async def _failure_alert_parent_gate(
    cur: Any,
    report_rows: Sequence[Mapping[str, Any]],
    *,
    max_attempts: int,
) -> str:
    """Return ``send``, ``recovered``, or ``unresolved`` for a failure notice.

    A native ``sent`` item clears that target even when its outer row is
    still a stale failure. Any unresolved native item blocks the notice. The
    outer row is the terminal source only when the ledger is silent. A saved
    text body uses the same gate as a card batch. Mixed kinds stay unresolved.
    """
    kinds = {
        str(_payload_dict(row.get("payload_json")).get("content_kind") or "")
        for row in report_rows
    }
    if kinds not in ({"cards"}, {"text"}):
        return "unresolved"
    saw_terminal = False
    for row in report_rows:
        ledger = await _native_card_ledger_state(cur, row)
        if ledger == "unresolved":
            return "unresolved"
        if ledger == "sent":
            continue
        if card_delivery_is_terminal(row, max_attempts=max_attempts):
            saw_terminal = True
    if saw_terminal:
        return "send"
    return "recovered"


async def _skip_unsent_failure_alerts(cur: Any, execution_id: str) -> None:
    await cur.execute(
        """
        UPDATE dalton_notify_deliveries
        SET status = 'skipped',
            error_code = 'report_recovered',
            updated_at = NOW()
        WHERE lower(execution_id) = lower(%s)
          AND COALESCE(payload_json->>'source', '') = 'automation_report_failure_alert'
          AND status IN ('pending', 'failed')
        """,
        (execution_id,),
    )


async def _authorize_failure_alert_row(
    cur: Any,
    conn: Any,
    *,
    execution_id: str,
    target: str,
    row: Mapping[str, Any],
    report_rows: Sequence[Mapping[str, Any]],
    resolve_enabled_fn: Callable[[str | None], Awaitable[bool]] | None = None,
    resolve_overrides_fn: Callable[[str | None], Awaitable[dict[str, bool]]] | None = None,
    resolve_targets_fn: Callable[[str | None], Awaitable[list[str]]] | None = None,
    resolve_routes_fn: Callable[[str | None], Awaitable[dict[str, list[str]]]] | None = None,
    is_admin_fn: Callable[[str | None], Awaitable[bool]] | None = None,
) -> dict[str, Any]:
    """Authorize one saved failure notice without widening the original cards."""
    from src.dalton.database.data_task_notifications import _parse_requested_notify_target
    from src.dalton.notify.dispatch import evaluate_user_notify_eligibility

    payload = _payload_dict(row.get("payload_json"))
    items, item_err = native_items_from_failure_alert_payload(payload)
    if item_err or items is None:
        return _deny_report(
            status="failed",
            code=item_err or "payload_invalid",
            message="Saved failure notice is not one text item.",
        )
    if not report_rows:
        return _deny_report(
            status="failed",
            code="payload_invalid",
            message="The original card batch for this failure notice is missing.",
        )
    parent = _payload_dict(report_rows[0].get("payload_json"))
    parent_hash = str(parent.get("content_sha256") or "")
    parent_run = str(parent.get("report_run_id") or "")
    parent_kind = str(parent.get("content_kind") or "")
    if (
        parent_kind not in {"cards", "text"}
        or not parent_hash
        or not parent_run
        or any(
            str(_payload_dict(item.get("payload_json")).get("content_kind") or "")
            != parent_kind
            or str(_payload_dict(item.get("payload_json")).get("content_sha256") or "")
            != parent_hash
            or str(_payload_dict(item.get("payload_json")).get("report_run_id") or "")
            != parent_run
            for item in report_rows
        )
    ):
        return _deny_report(
            status="failed",
            code="payload_invalid",
            message="The original card batch does not match this failure notice.",
        )
    stored_execution = str(payload.get("first_execution_id") or "").strip()
    original_execution = str(payload.get("original_execution_id") or "").strip()
    row_execution = str(row.get("execution_id") or "").strip()
    parent_execution = str(parent.get("first_execution_id") or "").strip()
    if (
        not _UUID_RE.fullmatch(stored_execution)
        or stored_execution.lower() != row_execution.lower()
        or stored_execution.lower() != execution_id.lower()
        or original_execution.lower() != stored_execution.lower()
        or parent_execution.lower() != stored_execution.lower()
        or str(payload.get("original_content_sha256") or "") != parent_hash
        or str(payload.get("original_report_run_id") or "") != parent_run
    ):
        return _deny_report(
            status="failed",
            code="payload_invalid",
            message="Saved failure notice does not match the original card batch.",
        )
    owner_user_id = str(payload.get("owner_user_id") or "").strip()
    automation_id = str(payload.get("automation_id") or "").strip()
    if (
        not owner_user_id
        or owner_user_id != str(row.get("user_id") or "").strip()
        or owner_user_id != str(parent.get("owner_user_id") or "").strip()
        or not _UUID_RE.fullmatch(automation_id)
        or automation_id.lower() != str(row.get("automation_id") or "").strip().lower()
        or automation_id.lower() != str(parent.get("automation_id") or "").strip().lower()
    ):
        return _deny_report(
            status="failed",
            code="owner_mismatch",
            message="Saved failure notice owner does not match the original report.",
        )
    frozen_snapshot = failure_target_snapshot_of(parent)
    alert_snapshot = payload.get("target_snapshot")
    if frozen_snapshot is None or not isinstance(alert_snapshot, list):
        return _deny_report(
            status="failed",
            code="payload_invalid",
            message="Saved failure recipients are missing.",
        )
    if target not in frozen_snapshot or target not in alert_snapshot:
        return _deny_report(
            status="skipped",
            code="target_removed",
            message="The requested target is not in the frozen failure recipients.",
        )
    await cur.execute(
        """
        SELECT automation_id::text AS automation_id,
               user_id,
               workspace_id::text AS workspace_id,
               name,
               metadata,
               scope,
               notify_storage_mode,
               notify_enabled,
               notify_routes
        FROM automations
        WHERE automation_id = %s::uuid
        """,
        (automation_id,),
    )
    automation_row = await cur.fetchone()
    if not isinstance(automation_row, Mapping):
        return _deny_report(
            status="skipped",
            code="profile_invalid",
            message="The report task no longer exists.",
        )
    if str(automation_row.get("user_id") or "").strip() != owner_user_id:
        return _deny_report(
            status="failed",
            code="owner_mismatch",
            message="The task owner no longer matches the saved failure notice.",
        )
    automation = _automation_view(automation_row)
    is_ops_source = (
        payload.get("failure_targets_source") == FAILURE_TARGETS_SOURCE_OPS_SETTINGS
        or parent.get("failure_targets_source") == FAILURE_TARGETS_SOURCE_OPS_SETTINGS
    )
    gate_include_chats: bool | None = None
    from src.dalton.settings import is_coverage_units_enabled

    if is_coverage_units_enabled() and not is_ops_source:
        from src.dalton.notify.dispatch import (
            _normalize_coverage_unit_version,
            _resolve_unit_managed_notify_gate,
        )

        stamped_uid = str(
            payload.get("coverage_unit_id") or parent.get("coverage_unit_id") or ""
        ).strip()
        stamped_ver = payload.get("coverage_unit_version")
        if stamped_ver is None:
            stamped_ver = parent.get("coverage_unit_version")
        if not stamped_uid:
            await cur.execute(
                """
                SELECT coverage_unit_id::text AS coverage_unit_id,
                       coverage_unit_version
                FROM automation_executions
                WHERE automation_execution_id = %s::uuid
                """,
                (row_execution,),
            )
            exec_row = await cur.fetchone()
            if isinstance(exec_row, Mapping):
                stamped_uid = str(exec_row.get("coverage_unit_id") or "").strip()
                if stamped_ver is None:
                    stamped_ver = exec_row.get("coverage_unit_version")
        gate_ok, gate_reason, _, gate_include_chats = await _resolve_unit_managed_notify_gate(
            owner_user_id,
            str(automation_row.get("workspace_id") or ""),
            automation,
            stamped_unit_id=stamped_uid,
            stamped_unit_version=_normalize_coverage_unit_version(stamped_ver),
            target=target,
            conn=conn,
        )
        if not gate_ok:
            return _deny_report(
                status="skipped",
                code=gate_reason or "not_unit_lead_analyst",
                message="The coverage unit handoff or target policy no longer permits delivering this failure notice.",
            )
    parsed, err = parse_report_profile(automation.get("metadata"))
    if err or parsed is None or str(parsed.get("profile") or "") != str(payload.get("profile") or ""):
        return _deny_report(
            status="skipped",
            code="profile_invalid",
            message="The current report profile does not match this failure notice.",
        )
    if not is_ops_source:
        live_targets = parsed.get("failure_targets")
        if not isinstance(live_targets, list) or target not in live_targets:
            return _deny_report(
                status="skipped",
                code="target_removed",
                message="The failure recipient is no longer on the current profile.",
            )
    parsed_target = _parse_requested_notify_target(target)
    if parsed_target is None:
        return _deny_report(
            status="failed",
            code="invalid_target",
            message="Saved failure target format is not allowed.",
        )
    platform, target_kind, raw_ident = parsed_target
    if target_kind == "group":
        canonical_target_address = f"{platform}:{raw_ident}"
        recipient_id = raw_ident
    elif target_kind == "dm":
        canonical_target_address = f"{platform}:@me"
        recipient_id = raw_ident
    else:
        return _deny_report(
            status="failed",
            code="invalid_target",
            message="Saved failure target format is not allowed.",
        )
    frozen_recipient = str(payload.get("reconcile_recipient_id") or "").strip()
    frozen_platform = str(payload.get("reconcile_platform") or "").strip().lower()
    frozen_canon = str(payload.get("reconcile_canonical_target") or "").strip()
    if frozen_recipient and (
        frozen_recipient != recipient_id
        or (frozen_platform and frozen_platform != platform)
        or (frozen_canon and frozen_canon != canonical_target_address)
    ):
        return _deny_report(
            status="failed",
            code="recipient_identity_conflict",
            message="Frozen failure recipient does not match the saved target.",
        )
    if not is_ops_source:
        from src.dalton.database import channel_gateway as channel_gateway_db

        user_tier = await channel_gateway_db.get_user_tier(owner_user_id)
        elig_kwargs = _resolver_kwargs(
            resolve_enabled_fn=resolve_enabled_fn,
            resolve_overrides_fn=resolve_overrides_fn,
            resolve_targets_fn=resolve_targets_fn,
            resolve_routes_fn=resolve_routes_fn,
            is_admin_fn=is_admin_fn,
        )
        if gate_include_chats is not None:
            elig_kwargs["include_chat_targets"] = gate_include_chats
        allowed, reason, _effective = await evaluate_user_notify_eligibility(
            owner_user_id,
            automation,
            target=target,
            **_on_held_conn(conn, elig_kwargs),
        )
        if not allowed:
            return _deny_report(
                status="skipped",
                code=reason or "toggle_off",
                message="Current notification settings do not allow this failure recipient.",
            )
        if is_company_system_user(owner_user_id):
            pass  # The company task's task-row route is the grant (``_authorize_all_targets``).
        elif target_kind == "group":
            ok_group, group_err, _name = await channel_gateway_db._verify_group_target_deliverable(
                cur,
                user_id=owner_user_id,
                user_tier=user_tier,
                platform=platform,
                chat_address=canonical_target_address,
                conn=conn,
            )
            if not ok_group:
                return _deny_report(
                    status="skipped",
                    code="target_revoked",
                    message=group_err or "Group failure target is no longer deliverable.",
                )
        else:
            bound = await _fetch_bound_dm_platform_user_id_in_tx(
                cur, owner_user_id=owner_user_id, platform=platform
            )
            if not bound or bound != raw_ident:
                return _deny_report(
                    status="skipped",
                    code="target_revoked",
                    message="The failure recipient is no longer bound to the owner.",
                )
    # Plan and claim do not receive the worker attempt cap. 3 is the same
    # default ``card_delivery_is_terminal`` and the sender use.
    parent_gate = await _failure_alert_parent_gate(
        cur,
        report_rows,
        max_attempts=3,
    )
    if parent_gate == "unresolved":
        return _deny_report(
            status="pending",
            code="parent_unresolved",
            message="A saved card item is still unresolved in the native ledger.",
        )
    if parent_gate == "recovered":
        await _skip_unsent_failure_alerts(cur, row_execution)
        return _deny_report(
            status="skipped",
            code="report_recovered",
            message="The saved card batch is no longer a certain terminal failure.",
        )
    return {
        "scope": "report",
        "allowed": True,
        "run_id": stored_execution.lower(),
        "job_key": automation_id.lower(),
        "owner_user_id": owner_user_id,
        "owner_platform_user_id": recipient_id if target_kind == "dm" else None,
        "platform": platform,
        "target_kind": target_kind,
        "requested_target": target,
        "canonical_target_address": canonical_target_address,
        "recipient_id": recipient_id,
        "items": items,
        "payload": payload,
        "ops_notify_source": is_ops_source,
        "is_failure_alert": True,
        "outer_channel": str(row.get("channel") or "").strip().lower(),
    }


async def authorize_saved_report_target(
    cur: Any,
    conn: Any,
    *,
    execution_id: str,
    target: str,
    delivery_source: str | None = None,
    resolve_enabled_fn: Callable[[str | None], Awaitable[bool]] | None = None,
    resolve_overrides_fn: Callable[[str | None], Awaitable[dict[str, bool]]] | None = None,
    resolve_targets_fn: Callable[[str | None], Awaitable[list[str]]] | None = None,
    resolve_routes_fn: Callable[[str | None], Awaitable[dict[str, list[str]]]] | None = None,
    is_admin_fn: Callable[[str | None], Awaitable[bool]] | None = None,
) -> dict[str, Any]:
    """Authorize one saved report target from immutable rows and live eligibility.

    ``scope="none"`` means this execution has no saved report; the caller keeps
    the data-task path. A report execution never falls through. The recipient
    is the identity frozen in the saved target, not a later account binding.
    """
    from src.dalton.database import channel_gateway as channel_gateway_db
    from src.dalton.database.data_task_notifications import _parse_requested_notify_target
    from src.dalton.notify.dispatch import evaluate_user_notify_eligibility

    exec_id = str(execution_id or "").strip()
    cleaned_target = str(target or "").strip()
    saved_rows_sql = """
        SELECT delivery_id::text AS delivery_id,
               execution_id,
               automation_id,
               user_id,
               channel,
               target,
               status,
               error_code,
               attempt_count,
               payload_json
        FROM dalton_notify_deliveries
        WHERE lower(execution_id) = lower(%s)
          AND COALESCE(payload_json->>'source', '') IN (
              'automation_report',
              'automation_report_failure_alert'
          )
        ORDER BY target ASC, delivery_id ASC
    """
    try:
        rows = await _lock_after_reconcile_advisories(
            cur,
            preview_sql=saved_rows_sql,
            locked_sql=saved_rows_sql + " FOR UPDATE",
            params=(exec_id,),
        )
    except _ReconcileLockSetChanged:
        return _deny_report(
            status="failed",
            code="payload_invalid",
            message="Saved report rows changed while locking.",
        )
    if not rows:
        return {"scope": "none"}
    report_rows = _report_rows_of(rows)
    alert_rows = [
        row
        for row in rows
        if is_failure_alert_payload(_payload_dict(row.get("payload_json")))
    ]
    report_match = [
        row for row in report_rows if str(row.get("target") or "").strip() == cleaned_target
    ]
    alert_match = [
        row for row in alert_rows if str(row.get("target") or "").strip() == cleaned_target
    ]
    cleaned_source = str(delivery_source or "").strip()
    choose_alert = False
    if len(alert_match) == 1:
        if not report_match:
            choose_alert = True
        elif len(report_match) == 1:
            if cleaned_source == FAILURE_ALERT_SOURCE:
                choose_alert = True
            elif cleaned_source == REPORT_SOURCE:
                choose_alert = False
            else:
                rep_status = str(report_match[0].get("status") or "").strip().lower()
                alert_status = str(alert_match[0].get("status") or "").strip().lower()
                try:
                    alert_attempts = int(alert_match[0].get("attempt_count") or 0)
                except (TypeError, ValueError):
                    alert_attempts = 0
                if (
                    card_delivery_is_terminal(report_match[0], max_attempts=3)
                    or rep_status in ("sent", "skipped")
                    or (alert_status == "pending" and alert_attempts > 0)
                ):
                    choose_alert = True
    if choose_alert:
        return await _authorize_failure_alert_row(
            cur,
            conn,
            execution_id=exec_id,
            target=cleaned_target,
            row=alert_match[0],
            report_rows=report_rows,
            resolve_enabled_fn=resolve_enabled_fn,
            resolve_overrides_fn=resolve_overrides_fn,
            resolve_targets_fn=resolve_targets_fn,
            resolve_routes_fn=resolve_routes_fn,
            is_admin_fn=is_admin_fn,
        )
    if len(report_match) != 1 or len(alert_match) > 1:
        if report_match or alert_match:
            return _deny_report(
                status="failed",
                code="payload_invalid",
                message="Saved report target and failure notice target overlap.",
            )
        return _deny_report(
            status="skipped",
            code="target_not_routed",
            message="Requested target is not in the saved report batch.",
        )
    row = report_match[0]
    payload = _payload_dict(row.get("payload_json"))
    if not is_automation_report_payload(payload):
        return _deny_report(
            status="failed",
            code="payload_invalid",
            message="Saved report payload is missing.",
        )
    stored_execution = str(payload.get("first_execution_id") or "").strip()
    row_execution = str(row.get("execution_id") or "").strip()
    if (
        not _UUID_RE.fullmatch(stored_execution)
        or stored_execution.lower() != row_execution.lower()
        or stored_execution.lower() != exec_id.lower()
    ):
        return _deny_report(
            status="failed",
            code="payload_invalid",
            message="Saved report execution does not match this request.",
        )
    owner_user_id = str(payload.get("owner_user_id") or "").strip()
    automation_id = str(payload.get("automation_id") or "").strip()
    row_owner = str(row.get("user_id") or "").strip()
    row_automation = str(row.get("automation_id") or "").strip()
    if (
        not owner_user_id
        or owner_user_id != row_owner
        or not _UUID_RE.fullmatch(automation_id)
        or automation_id.lower() != row_automation.lower()
    ):
        return _deny_report(
            status="failed",
            code="owner_mismatch",
            message="Saved report owner does not match the delivery row.",
        )
    items, item_err = native_items_from_report_payload(payload, target=cleaned_target)
    if item_err or items is None:
        return _deny_report(
            status="failed",
            code=item_err or "payload_invalid",
            message="Saved report body is not a native card batch, text body, or failure text.",
        )
    await cur.execute(
        """
        SELECT automation_id::text AS automation_id,
               user_id,
               workspace_id::text AS workspace_id,
               name,
               metadata,
               scope,
               notify_storage_mode,
               notify_enabled,
               notify_routes
        FROM automations
        WHERE automation_id = %s::uuid
        """,
        (automation_id,),
    )
    automation_row = await cur.fetchone()
    if not isinstance(automation_row, Mapping):
        return _deny_report(
            status="skipped",
            code="profile_invalid",
            message="The report task no longer exists.",
        )
    if str(automation_row.get("user_id") or "").strip() != owner_user_id:
        return _deny_report(
            status="failed",
            code="owner_mismatch",
            message="The task owner no longer matches the saved report.",
        )
    automation = _automation_view(automation_row)
    is_ops_failure_text = (
        str(payload.get("content_kind") or "") == "failure_text"
        and payload.get("failure_targets_source") == FAILURE_TARGETS_SOURCE_OPS_SETTINGS
    )
    gate_include_chats: bool | None = None
    from src.dalton.settings import is_coverage_units_enabled

    if is_coverage_units_enabled() and not is_ops_failure_text:
        from src.dalton.notify.dispatch import (
            _normalize_coverage_unit_version,
            _resolve_unit_managed_notify_gate,
        )

        stamped_uid = str(payload.get("coverage_unit_id") or "").strip()
        stamped_ver = payload.get("coverage_unit_version")
        if not stamped_uid:
            await cur.execute(
                """
                SELECT coverage_unit_id::text AS coverage_unit_id,
                       coverage_unit_version
                FROM automation_executions
                WHERE automation_execution_id = %s::uuid
                """,
                (row_execution,),
            )
            exec_row = await cur.fetchone()
            if isinstance(exec_row, Mapping):
                stamped_uid = str(exec_row.get("coverage_unit_id") or "").strip()
                if stamped_ver is None:
                    stamped_ver = exec_row.get("coverage_unit_version")
        gate_ok, gate_reason, _, gate_include_chats = await _resolve_unit_managed_notify_gate(
            owner_user_id,
            str(automation_row.get("workspace_id") or ""),
            automation,
            stamped_unit_id=stamped_uid,
            stamped_unit_version=_normalize_coverage_unit_version(stamped_ver),
            target=cleaned_target,
            conn=conn,
        )
        if not gate_ok:
            return _deny_report(
                status="skipped",
                code=gate_reason or "not_unit_lead_analyst",
                message="The coverage unit handoff or target policy no longer permits delivering this report.",
            )
    configured, config_code = saved_report_target_still_configured(
        automation,
        payload,
        cleaned_target,
    )
    if not configured:
        return _deny_report(
            status="skipped",
            code=config_code,
            message="The saved target is no longer on the current report profile.",
        )
    parsed_target = _parse_requested_notify_target(cleaned_target)
    if parsed_target is None:
        return _deny_report(
            status="failed",
            code="invalid_target",
            message="Saved report target format is not allowed.",
        )
    platform, target_kind, raw_ident = parsed_target
    if target_kind == "group":
        canonical_target_address = f"{platform}:{raw_ident}"
        recipient_id = raw_ident
    else:
        canonical_target_address = f"{platform}:@me"
        recipient_id = raw_ident
    frozen_recipient = str(payload.get("reconcile_recipient_id") or "").strip()
    frozen_platform = str(payload.get("reconcile_platform") or "").strip().lower()
    frozen_canon = str(payload.get("reconcile_canonical_target") or "").strip()
    if frozen_recipient and (
        frozen_recipient != recipient_id
        or (frozen_platform and frozen_platform != platform)
        or (frozen_canon and frozen_canon != canonical_target_address)
    ):
        return _deny_report(
            status="failed",
            code="recipient_identity_conflict",
            message="Frozen report recipient does not match the saved target.",
        )
    if not is_ops_failure_text:
        kwargs: dict[str, Any] = {}
        if gate_include_chats is not None:
            kwargs["include_chat_targets"] = gate_include_chats
        if resolve_enabled_fn is not None:
            kwargs["resolve_enabled_fn"] = resolve_enabled_fn
        if resolve_overrides_fn is not None:
            kwargs["resolve_overrides_fn"] = resolve_overrides_fn
        if resolve_targets_fn is not None:
            kwargs["resolve_targets_fn"] = resolve_targets_fn
        if resolve_routes_fn is not None:
            kwargs["resolve_routes_fn"] = resolve_routes_fn
        if is_admin_fn is not None:
            kwargs["is_admin_fn"] = is_admin_fn
        user_tier = await channel_gateway_db.get_user_tier(owner_user_id)
        allowed, reason, _effective = await evaluate_user_notify_eligibility(
            owner_user_id,
            automation,
            target=cleaned_target,
            **_on_held_conn(conn, kwargs),
        )
        if not allowed:
            skip_code = reason or "toggle_off"
            return _deny_report(
                status="skipped",
                code=skip_code,
                message="Current notification settings do not allow this saved target.",
            )
        if is_company_system_user(owner_user_id):
            pass  # The company task's task-row route is the grant (``_authorize_all_targets``).
        elif target_kind == "group":
            ok_group, group_err, _name = await channel_gateway_db._verify_group_target_deliverable(
                cur,
                user_id=owner_user_id,
                user_tier=user_tier,
                platform=platform,
                chat_address=canonical_target_address,
                conn=conn,
            )
            if not ok_group:
                return _deny_report(
                    status="skipped",
                    code="target_revoked",
                    message=group_err or "Group target is no longer deliverable.",
                )
        else:
            bound = await _fetch_bound_dm_platform_user_id_in_tx(
                cur, owner_user_id=owner_user_id, platform=platform
            )
            if not bound or bound != raw_ident:
                return _deny_report(
                    status="skipped",
                    code="target_revoked",
                    message="The saved personal target is no longer bound to the owner.",
                )
    resolved_workspace_id = (
        str(automation_row.get("workspace_id") or "").strip() or None
    )
    resolved_thread_id = (
        str(
            payload.get("conversation_thread_id")
            or payload.get("thread_id")
            or ""
        ).strip()
        or None
    )
    if not resolved_thread_id and _UUID_RE.fullmatch(row_execution):
        await cur.execute(
            """
            SELECT conversation_thread_id::text AS conversation_thread_id
            FROM automation_executions
            WHERE automation_execution_id = %s::uuid
            """,
            (row_execution,),
        )
        t_row = await cur.fetchone()
        if isinstance(t_row, Mapping):
            resolved_thread_id = (
                str(t_row.get("conversation_thread_id") or "").strip() or None
            )
    return {
        "scope": "report",
        "allowed": True,
        "run_id": stored_execution.lower(),
        "job_key": automation_id.lower(),
        "owner_user_id": owner_user_id,
        "owner_platform_user_id": recipient_id if target_kind == "dm" else None,
        "platform": platform,
        "target_kind": target_kind,
        "requested_target": cleaned_target,
        "canonical_target_address": canonical_target_address,
        "recipient_id": recipient_id,
        "items": items,
        "payload": payload,
        "workspace_id": resolved_workspace_id,
        "thread_id": resolved_thread_id,
        "ops_notify_source": is_ops_failure_text,
        "outer_channel": str(row.get("channel") or "").strip().lower(),
    }
