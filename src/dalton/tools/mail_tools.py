"""Direct LangChain tool ``dalton_mail`` for read-only personal Feishu Mail & Gmail.

Security invariants:
- Mounted in-process on the backend main agent only (zero sandbox or subagent exposure).
- Gated behind ``CapabilityId.FEISHU_MAIL`` and ``CapabilityId.GOOGLE_GMAIL`` via
  ``DALTON_TOOL_REGISTRY.any_capabilities``; provider branches are clamped to active
  capabilities and ``min_tier="non_external"``.
- Execution-layer check enforces ``is_internal_or_admin(caller_user_id)`` and rejects
  shared holders and ``system:dalton-company`` before any DB or token access.
- Access tokens are NEVER cached, logged, or returned; every upstream call acquires a
  short-lived token through ``ensure_fresh_access_token(...)`` outside DB locks.
- Two-phase private surface guard: pre-check without touch before token acquisition,
  then atomic re-verify + ``record_touch_now=True`` under ``FOR UPDATE`` with the real
  ``(auth_epoch, provider_account_id)`` right before upstream HTTP calls.
- Supports both interactive private chats (Home, 1:1 DM, private workspace) and personal
  automations running in the owner's Home, 1:1 DM, or private workspace.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from datetime import time as dt_time
from email.utils import parseaddr
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
from langchain_core.messages import ToolMessage
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, tool
from langgraph.types import Command
from pydantic import WithJsonSchema

from src.dalton.access_tiers import is_company_system_user, is_internal_or_admin
from src.dalton.capabilities import (
    CapabilityId,
    effective_capabilities,
    get_connector_providers_summary,
    is_connector_service_ready,
)
from src.dalton.database import user_integrations as db
from src.dalton.database.user_integrations import IntegrationRow, IntegrationStatus
from src.dalton.integrations.constants import (
    FEISHU_MAIL_READONLY_SCOPES,
    GOOGLE_GMAIL_MIN_SCOPES,
)
from src.dalton.integrations.feishu_mail import (
    FeishuMailAPIError,
    FeishuPersonalMailClient,
    FeishuPersonalMailClientProtocol,
)
from src.dalton.integrations.google_mail import (
    GmailAPIError,
    GmailPersonalMailClient,
    GmailPersonalMailClientProtocol,
    extract_body_and_links,
    normalize_gmail_message,
    parse_feishu_mail_message,
)
from src.dalton.services.personal_integration_guard import (
    PersonalSurfaceDeniedError,
    claim_first_touch_notice_if_needed,
    extract_surface_context,
    verify_personal_integration_surface,
)
from src.dalton.services.user_integrations_oauth import (
    IntegrationNeedsReauthError,
    IntegrationNotConnectedError,
    MissingRequiredScopesError,
    PersonalIntegrationError,
    ensure_fresh_access_token,
)
from src.dalton.settings import get_deployment_timezone
from src.server.database.shared_workspaces import is_holder
from src.tools.secretary._commands import InjectedToolCallId

logger = logging.getLogger(__name__)

MailActionArg = Annotated[
    str,
    WithJsonSchema(
        {
            "type": "string",
            "enum": [
                "list_folders",
                "search_messages",
                "read_message",
            ],
        }
    ),
]
MailProviderLiteral = Literal["auto", "feishu", "google"]

_MAIL_ACTIONS: frozenset[str] = frozenset(
    {"list_folders", "search_messages", "read_message"}
)
_SETTINGS_INTEGRATIONS_PATH = "/settings?tab=integrations#dalton-personal-integrations"

_DEFAULT_LIMIT = 10
_MIN_LIMIT = 1
_MAX_LIMIT = 25

_FEISHU_DEFAULT_LOOKBACK_DAYS = 7
_FEISHU_PAGE_SIZE = 20
_FEISHU_MAX_SCAN_MESSAGES = 100
_FEISHU_SCAN_TIMEOUT_SECONDS = 30.0
_FEISHU_CONSECUTIVE_OLDER_STOP = 3
# Feishu throttles per-user mail reads (code 99991400) well below 5 parallel calls.
_FETCH_CONCURRENCY = 2
_FEISHU_RATE_LIMIT_CODE = 99991400
_FEISHU_RATE_LIMIT_RETRIES = 3

_SEARCH_BODY_MAX_CHARS = 2_000
_SEARCH_LINKS_MAX = 100
_READ_BODY_MAX_CHARS = 30_000
_READ_LINKS_MAX = 200

_MAIL_HTTP_TIMEOUT = httpx.Timeout(connect=5.0, read=20.0, write=10.0, pool=5.0)
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_FULL_EMAIL_RE = re.compile(r"^[^@\s<>\"',;]+@[^@\s<>\"',;]+\.[^@\s<>\"',;]+$")
_TIMED_OUT = object()

_GMAIL_SYSTEM_LABELS: frozenset[str] = frozenset(
    {
        "INBOX",
        "SENT",
        "STARRED",
        "IMPORTANT",
        "UNREAD",
        "DRAFT",
        "SPAM",
        "TRASH",
        "CATEGORY_PERSONAL",
        "CATEGORY_SOCIAL",
        "CATEGORY_PROMOTIONS",
        "CATEGORY_UPDATES",
        "CATEGORY_FORUMS",
    }
)


def _tool_command(payload: Mapping[str, Any], tool_call_id: str) -> Command:
    return Command(
        update={
            "messages": [
                ToolMessage(
                    content=json.dumps(dict(payload), ensure_ascii=False, default=str),
                    tool_call_id=tool_call_id,
                    name="dalton_mail",
                ),
            ],
        }
    )


def _error_command(
    error: str,
    message: str,
    tool_call_id: str,
    **extra: Any,
) -> Command:
    payload: dict[str, Any] = {
        "ok": False,
        "success": False,
        "error": error,
        "message": message,
    }
    payload.update(extra)
    return _tool_command(payload, tool_call_id)


def _provider_display_name(provider: str) -> str:
    return "Gmail" if provider == "google" else "飞书邮箱"


def _enabled_mail_providers() -> list[str]:
    caps = effective_capabilities()
    providers: list[str] = []
    if CapabilityId.FEISHU_MAIL in caps:
        providers.append("feishu")
    if CapabilityId.GOOGLE_GMAIL in caps:
        providers.append("google")
    return providers


def _required_scopes_for(provider: str) -> tuple[str, ...]:
    if provider == "google":
        return GOOGLE_GMAIL_MIN_SCOPES
    return FEISHU_MAIL_READONLY_SCOPES


def _provider_not_ready_command(
    providers: Sequence[str],
    tool_call_id: str,
) -> Command | None:
    """Return admin-setup guidance when every requested mail provider is not ready."""
    summary = get_connector_providers_summary()
    not_ready = [
        p for p in providers if not is_connector_service_ready(summary.get(p), "mail")
    ]
    if not not_ready or len(not_ready) < len(providers):
        return None
    names = "或".join(_provider_display_name(p) for p in not_ready)
    missing_creds = any(
        not bool((summary.get(p) or {}).get("credentials_ready")) for p in not_ready
    )
    if missing_creds:
        msg = (
            f"当前部署已开启{names}功能，但管理员尚未在「部署设置 → 集成凭据」完成客户端凭据配置，"
            f"暂无法自助连接，请联系管理员完成配置后再试。"
        )
    else:
        msg = (
            f"当前部署已开启{names}功能，但管理员尚未完成公开回调地址或服务端加密配置，"
            f"暂无法自助连接，请联系管理员完成配置后再试。"
        )
    return _error_command(
        "provider_not_ready",
        msg,
        tool_call_id,
        providers=list(not_ready),
        ready=False,
    )


def _auth_error_command(
    exc: Exception,
    *,
    provider: str,
    tool_call_id: str,
) -> Command:
    pname = _provider_display_name(provider)
    if isinstance(exc, MissingRequiredScopesError) or (
        isinstance(exc, IntegrationNeedsReauthError)
        and getattr(exc, "code", None) == "missing_required_scopes"
    ):
        return _error_command(
            "needs_reauth",
            f"你的{pname}当前授权权限不足，请前往「设置 → 集成」（{_SETTINGS_INTEGRATIONS_PATH}）"
            f"重新授权并勾选所需邮箱只读权限后再试。",
            tool_call_id,
            code="missing_required_scopes",
            provider=provider,
            settings_path=_SETTINGS_INTEGRATIONS_PATH,
        )
    if isinstance(exc, IntegrationNeedsReauthError):
        return _error_command(
            "needs_reauth",
            f"你的{pname}授权已失效，请前往「设置 → 集成」（{_SETTINGS_INTEGRATIONS_PATH}）重新授权后再试。",
            tool_call_id,
            code=getattr(exc, "code", "needs_reauth"),
            provider=provider,
            settings_path=_SETTINGS_INTEGRATIONS_PATH,
        )
    if isinstance(exc, IntegrationNotConnectedError):
        return _error_command(
            "not_connected",
            f"你尚未连接{pname}，请前往「设置 → 集成」（{_SETTINGS_INTEGRATIONS_PATH}）完成连接。",
            tool_call_id,
            provider=provider,
            settings_path=_SETTINGS_INTEGRATIONS_PATH,
        )
    return _error_command(
        "mail_auth_failed",
        str(exc),
        tool_call_id,
        provider=provider,
        settings_path=_SETTINGS_INTEGRATIONS_PATH,
    )


def _api_error_command(
    exc: FeishuMailAPIError | GmailAPIError,
    *,
    provider: str,
    tool_call_id: str,
    not_found_as_message_missing: bool = False,
) -> Command:
    pname = _provider_display_name(provider)
    if not_found_as_message_missing and exc.status_code == 404:
        return _error_command(
            "message_not_found",
            f"未在{pname}中找到该邮件，可能已被删除或 message_id 不属于当前邮箱。",
            tool_call_id,
            provider=provider,
        )
    if exc.is_scope_denied:
        return _error_command(
            "needs_reauth",
            f"你的{pname}当前授权权限不足，请前往「设置 → 集成」（{_SETTINGS_INTEGRATIONS_PATH}）"
            f"重新授权并勾选所需邮箱只读权限后再试。",
            tool_call_id,
            code="missing_required_scopes",
            provider=provider,
            settings_path=_SETTINGS_INTEGRATIONS_PATH,
        )
    if exc.is_token_invalid:
        return _error_command(
            "needs_reauth",
            f"你的{pname}授权已失效，请前往「设置 → 集成」（{_SETTINGS_INTEGRATIONS_PATH}）重新授权后再试。",
            tool_call_id,
            code="needs_reauth",
            provider=provider,
            settings_path=_SETTINGS_INTEGRATIONS_PATH,
        )
    return _error_command(
        "mail_read_failed",
        f"读取{pname}失败：{exc}",
        tool_call_id,
        provider=provider,
    )


def _resolve_zoneinfo(tz_name: str | None) -> tuple[str, ZoneInfo]:
    default_tz = get_deployment_timezone()
    cleaned = str(tz_name or "").strip() or default_tz
    try:
        return cleaned, ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return default_tz, ZoneInfo(default_tz)


def _parse_time_bound_ms(
    raw_value: str | None,
    *,
    tz: ZoneInfo,
    is_until: bool,
) -> int | None:
    if raw_value is None:
        return None
    text = str(raw_value).strip()
    if not text:
        return None
    if _DATE_ONLY_RE.match(text):
        parsed_date = date.fromisoformat(text)
        if is_until:
            dt = datetime.combine(parsed_date, dt_time(23, 59, 59, 999000), tzinfo=tz)
        else:
            dt = datetime.combine(parsed_date, dt_time(0, 0, 0, 0), tzinfo=tz)
        return int(dt.timestamp() * 1000)

    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz)
    return int(dt.timestamp() * 1000)


def _format_received_at(internal_date_ms: int | None, tz: ZoneInfo) -> str | None:
    if internal_date_ms is None:
        return None
    return datetime.fromtimestamp(internal_date_ms / 1000.0, tz=UTC).astimezone(tz).isoformat(
        timespec="seconds"
    )


def _clamp_limit(limit: Any) -> int:
    try:
        val = int(limit)
    except (TypeError, ValueError):
        return _DEFAULT_LIMIT
    return max(_MIN_LIMIT, min(val, _MAX_LIMIT))


def _is_valid_message_id(message_id: str) -> bool:
    if not message_id:
        return False
    return not (
        any(ch in message_id for ch in ("/", "\\", "?", "#", "\r", "\n"))
        or ".." in message_id
    )


def _build_feishu_folder_paths(folders: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    by_id: dict[str, Mapping[str, Any]] = {}
    for f in folders:
        fid = str(f.get("id") or "").strip()
        if fid:
            by_id[fid] = f

    def _path_for(fid: str) -> str:
        parts: list[str] = []
        visited: set[str] = set()
        cur_id: str | None = fid
        while cur_id and cur_id not in visited and cur_id in by_id:
            visited.add(cur_id)
            item = by_id[cur_id]
            name = str(item.get("name") or cur_id).strip()
            parts.append(name)
            parent = str(item.get("parent_folder_id") or "").strip() or None
            cur_id = parent
        parts.reverse()
        return "/".join(parts)

    enriched: list[dict[str, Any]] = []
    for f in folders:
        fid = str(f.get("id") or "").strip()
        if not fid:
            continue
        name = str(f.get("name") or fid).strip()
        path = _path_for(fid)
        entry: dict[str, Any] = {
            "id": fid,
            "name": name,
            "provider": "feishu",
        }
        if path and path != name:
            entry["path"] = path
        if f.get("parent_folder_id"):
            entry["parent_folder_id"] = str(f["parent_folder_id"])
        if f.get("unread_message_count") is not None:
            entry["unread_message_count"] = int(f["unread_message_count"])
        enriched.append(entry)
    return enriched


def _resolve_feishu_folder_choice(
    folder_query: str,
    folders: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, str] | None, tuple[str, str, dict[str, Any]] | None]:
    target = folder_query.strip()
    target_low = target.lower()
    enriched = _build_feishu_folder_paths(folders)

    exact_id = [f for f in enriched if f["id"] == target]
    if len(exact_id) == 1:
        m = exact_id[0]
        return {"id": m["id"], "name": m["name"]}, None

    path_or_name_matches = [
        f
        for f in enriched
        if f["name"].lower() == target_low
        or str(f.get("path") or "").lower() == target_low
    ]
    if len(path_or_name_matches) == 1:
        m = path_or_name_matches[0]
        return {"id": m["id"], "name": m["name"]}, None
    if len(path_or_name_matches) > 1:
        candidates = [
            {
                "id": m["id"],
                "name": m["name"],
                **({"path": m["path"]} if m.get("path") else {}),
            }
            for m in path_or_name_matches
        ]
        return None, (
            "folder_ambiguous",
            f"飞书邮箱中存在多个名为 '{target}' 的文件夹，请传入精确的文件夹 id 或「父/子」路径重试。",
            {"folder": target, "candidates": candidates},
        )

    avail = [f.get("path") or f["name"] for f in enriched]
    return None, (
        "folder_not_found",
        f"未在飞书邮箱中找到文件夹 '{target}'。可用文件夹：{', '.join(avail) if avail else '（无）'}。",
        {
            "folder": target,
            "available_folders": [
                {
                    "id": f["id"],
                    "name": f["name"],
                    **({"path": f["path"]} if f.get("path") else {}),
                }
                for f in enriched
            ],
        },
    )


def _resolve_google_label_choice(
    folder_query: str,
    labels: Sequence[Mapping[str, Any]],
) -> tuple[dict[str, str] | None, tuple[str, str, dict[str, Any]] | None]:
    target = folder_query.strip()
    target_low = target.lower()
    normalized = [
        {
            "id": str(lb.get("id") or "").strip(),
            "name": str(lb.get("name") or lb.get("id") or "").strip(),
        }
        for lb in labels
        if str(lb.get("id") or "").strip()
    ]

    exact_id = [lb for lb in normalized if lb["id"] == target]
    if len(exact_id) == 1:
        return exact_id[0], None

    name_matches = [
        lb
        for lb in normalized
        if lb["name"].lower() == target_low or lb["id"].lower() == target_low
    ]
    if len(name_matches) == 1:
        return name_matches[0], None
    if len(name_matches) > 1:
        return None, (
            "folder_ambiguous",
            f"Gmail 中存在多个名为 '{target}' 的标签，请传入精确的标签 id 重试。",
            {"folder": target, "candidates": name_matches},
        )

    avail = [lb["name"] for lb in normalized]
    return None, (
        "folder_not_found",
        f"未在 Gmail 中找到标签 '{target}'。可用标签：{', '.join(avail) if avail else '（无）'}。",
        {"folder": target, "available_folders": normalized},
    )


def _sanitize_gmail_query_term(value: str) -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", value).strip()
    return cleaned.replace("\\", "\\\\").replace('"', '\\"')


def _build_gmail_search_query(
    *,
    sender: str | None,
    subject_contains: str | None,
    since_ms: int | None,
    until_ms: int | None,
) -> str | None:
    clauses: list[str] = []
    if sender and sender.strip():
        clauses.append(f'from:"{_sanitize_gmail_query_term(sender)}"')
    if subject_contains and subject_contains.strip():
        clauses.append(f'subject:"{_sanitize_gmail_query_term(subject_contains)}"')
    if since_ms is not None:
        clauses.append(f"after:{max(0, since_ms // 1000)}")
    if until_ms is not None:
        clauses.append(f"before:{max(0, (until_ms // 1000) + 1)}")
    return " ".join(clauses) if clauses else None


def _matches_sender(
    candidates: Sequence[str],
    sender_filter: str | None,
    *,
    sender_emails: Sequence[str] | None = None,
) -> bool:
    if not sender_filter or not sender_filter.strip():
        return True
    needle = sender_filter.strip().lower()
    if "@" in needle and _FULL_EMAIL_RE.match(needle):
        parsed_emails: list[str] = [
            str(e).strip().lower() for e in (sender_emails or ()) if str(e or "").strip()
        ]
        if not parsed_emails:
            for c in candidates:
                addr = parseaddr(str(c or ""))[1].strip().lower()
                if addr:
                    parsed_emails.append(addr)
        return any(email == needle for email in parsed_emails)
    return any(needle in str(c).lower() for c in candidates if c)


def _matches_subject(subject: str, subject_filter: str | None) -> bool:
    if not subject_filter or not subject_filter.strip():
        return True
    return subject_filter.strip().lower() in (subject or "").lower()


def _format_message_item(
    parsed: Mapping[str, Any],
    *,
    tz: ZoneInfo,
    max_body_chars: int,
    max_links: int,
    include_details: bool,
) -> dict[str, Any]:
    extracted = extract_body_and_links(
        plain_text=str(parsed.get("body_plain_text") or "") or None,
        html_content=str(parsed.get("body_html") or "") or None,
        max_body_chars=max_body_chars,
        max_links=max_links,
    )
    # Fallback when a pre-normalized stub omits raw body_plain_text/body_html
    if not extracted["body_text"] and parsed.get("body_text"):
        raw_text = str(parsed.get("body_text") or "")
        body_truncated = len(raw_text) > max_body_chars
        extracted["body_text"] = raw_text[:max_body_chars] if body_truncated else raw_text
        extracted["body_truncated"] = body_truncated
    if not extracted["links"] and isinstance(parsed.get("links"), list):
        raw_links = [str(u) for u in parsed["links"] if str(u).strip()]
        extracted["links_truncated"] = len(raw_links) > max_links
        extracted["links"] = raw_links[:max_links]

    item: dict[str, Any] = {
        "message_id": str(parsed.get("message_id") or ""),
        "provider": str(parsed.get("provider") or ""),
        "sender": str(parsed.get("sender") or ""),
        "sender_email": str(parsed.get("sender_email") or ""),
        "subject": str(parsed.get("subject") or ""),
        "received_at": _format_received_at(parsed.get("internal_date_ms"), tz),
        "body_text": extracted["body_text"],
        "body_truncated": bool(extracted["body_truncated"]),
        "links": extracted["links"],
    }
    if extracted["links_truncated"]:
        item["links_truncated"] = True
    if include_details:
        item["to"] = list(parsed.get("to") or [])
        item["cc"] = list(parsed.get("cc") or [])
        item["attachments"] = [
            {
                "filename": str(att.get("filename") or ""),
                "mime_type": str(att.get("mime_type") or "application/octet-stream"),
            }
            for att in (parsed.get("attachments") or [])
            if isinstance(att, Mapping) and str(att.get("filename") or "").strip()
        ]
    return item


def create_mail_tools(
    *,
    feishu_client: FeishuPersonalMailClientProtocol | None = None,
    google_client: GmailPersonalMailClientProtocol | None = None,
) -> list[BaseTool]:
    """Build the ``dalton_mail`` direct tool for the main agent."""

    async def _attach_persisted_notice(thread_id: str, res: dict[str, Any]) -> dict[str, Any]:
        notice = await claim_first_touch_notice_if_needed(thread_id, service="mail")
        if notice:
            res["first_touch_notice"] = notice
        return res

    @tool("dalton_mail")
    async def dalton_mail(
        action: MailActionArg,
        provider: MailProviderLiteral = "auto",
        folder: str | None = None,
        sender: str | None = None,
        subject_contains: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = _DEFAULT_LIMIT,
        message_id: str | None = None,
        config: RunnableConfig = None,  # type: ignore[assignment]
        tool_call_id: Annotated[str, InjectedToolCallId] = "",
    ) -> Command:
        """Read the signed-in user's own connected Feishu Mail (`feishu`) or Gmail (`google`) in private Home, 1:1 DM, private workspaces, or personal automations.
        Read-only: supports listing folders, searching, and reading messages only. `search_messages` returns at most 25 messages (`body_text` capped at 2,000 chars each) and scans at most the latest 100 messages on Feishu.

        Args:
            action: `"list_folders"`, `"search_messages"`, or `"read_message"`.
            provider: `"feishu"` or `"google"`; `"auto"` picks the sole connected mailbox and asks you to choose when both are connected (`list_folders` lists both).
            folder: Folder/label name or ID for `search_messages` (e.g. `"Vendor"`). Defaults to `"INBOX"` on Feishu (searches one folder at a time; call `list_folders` if unsure) and all mail outside Spam and Trash on Gmail.
            sender: Case-insensitive sender email or name/domain substring for `search_messages`.
            subject_contains: Case-insensitive subject substring for `search_messages`.
            since: Inclusive start time (`YYYY-MM-DD` or ISO 8601) for `search_messages`; Feishu defaults to 7 days ago.
            until: Inclusive end time (`YYYY-MM-DD` or ISO 8601) for `search_messages`.
            limit: Max matched messages to return for `search_messages` (1-25, default 10).
            message_id: Message ID to fetch in full with `read_message` (up to 30,000 chars).

        Returns:
            For `list_folders`: folder/label IDs and names. For `search_messages`: matched messages with `message_id`, `sender`, `subject`, `received_at`, `body_text` (`body_truncated=true` when clipped; pass `message_id` to `read_message` for full text), and raw `links` (all HTTP/HTTPS URLs including unsubscribe links; filter them yourself). For `read_message`: the full message with `to`, `cc`, and `attachments`.
        """
        act = str(action or "").strip().lower()
        if act not in _MAIL_ACTIONS:
            return _error_command(
                "invalid_action",
                f"不支持的邮箱动作 '{action}'，仅支持只读动作 list_folders、search_messages 或 read_message。",
                tool_call_id,
            )

        enabled_providers = _enabled_mail_providers()
        if not enabled_providers:
            return _error_command(
                "capability_disabled",
                "当前部署尚未开启个人邮箱功能，请联系管理员在部署设置中启用飞书邮箱或 Gmail。",
                tool_call_id,
            )

        req_provider = str(provider or "auto").strip().lower()
        if req_provider not in ("auto", "feishu", "google"):
            return _error_command(
                "invalid_provider",
                "provider 仅支持 'auto'、'feishu' 或 'google'。",
                tool_call_id,
            )
        if req_provider != "auto" and req_provider not in enabled_providers:
            return _error_command(
                "provider_capability_disabled",
                f"当前部署尚未开启{_provider_display_name(req_provider)}功能。",
                tool_call_id,
            )

        surface_ctx = extract_surface_context(config)
        caller_user_id = surface_ctx["caller_user_id"]
        thread_id = surface_ctx["thread_id"]
        if not caller_user_id:
            return _error_command(
                "missing_identity",
                "无法识别当前用户身份，请在本人登录会话或个人自动任务中使用个人邮箱。",
                tool_call_id,
            )

        # Execution-layer gate: never allow external users, company system user, or shared holders.
        if (
            is_holder(caller_user_id)
            or is_company_system_user(caller_user_id)
            or not await is_internal_or_admin(caller_user_id)
        ):
            return _error_command(
                "permission_denied",
                "个人邮箱功能仅限内部成员在本人私密会话或个人自动任务中使用。",
                tool_call_id,
            )

        cfg = (config or {}).get("configurable") if isinstance(config, Mapping) else {}
        tz_name, tz_info = _resolve_zoneinfo(
            cfg.get("timezone") if isinstance(cfg, Mapping) else None
        )

        # Validate action-specific arguments before DB/upstream calls
        since_ms: int | None = None
        until_ms: int | None = None
        clamped_limit = _clamp_limit(limit)
        cleaned_message_id: str | None = None

        if act == "read_message":
            raw_mid = str(message_id or "").strip()
            if not raw_mid:
                return _error_command(
                    "missing_message_id",
                    "执行 read_message 需要提供 message_id。",
                    tool_call_id,
                )
            if not _is_valid_message_id(raw_mid):
                return _error_command(
                    "invalid_message_id",
                    "message_id 格式无效，请传入 search_messages 返回的有效 message_id。",
                    tool_call_id,
                )
            cleaned_message_id = raw_mid
        elif act == "search_messages":
            try:
                since_ms = _parse_time_bound_ms(since, tz=tz_info, is_until=False)
                until_ms = _parse_time_bound_ms(until, tz=tz_info, is_until=True)
            except ValueError:
                return _error_command(
                    "invalid_time_range",
                    "since 或 until 时间格式无效，请使用 YYYY-MM-DD 或 ISO 8601 国际标准时间格式（如 2026-12-04T00:00:00+08:00）。",
                    tool_call_id,
                )
            if since_ms is not None and until_ms is not None and until_ms < since_ms:
                return _error_command(
                    "invalid_time_range",
                    "时间范围无效：until 早于 since，请调整后重试。",
                    tool_call_id,
                )

        # PHASE 1: Pre-check private surface BEFORE reading or disclosing user connections
        precheck_provider = req_provider if req_provider != "auto" else enabled_providers[0]
        try:
            await verify_personal_integration_surface(
                config,
                provider=precheck_provider,
                service="mail",
                record_touch_now=False,
            )
        except PersonalSurfaceDeniedError as exc:
            return _error_command(
                exc.code,
                exc.message,
                tool_call_id,
                retry_later=exc.is_purge_wait,
            )

        # Resolve user's mail connections (metadata only; tokens fetched via ensure_fresh_access_token)
        all_conns = await db.list_user_connections(caller_user_id)
        mail_conns: dict[str, IntegrationRow] = {
            c.provider: c
            for c in all_conns
            if c.service == "mail" and c.provider in enabled_providers
        }
        connected_rows: dict[str, IntegrationRow] = {
            p: c
            for p, c in mail_conns.items()
            if c.status in (IntegrationStatus.CONNECTED, IntegrationStatus.REFRESH_AMBIGUOUS)
        }
        reauth_rows: dict[str, IntegrationRow] = {
            p: c
            for p, c in mail_conns.items()
            if c.status == IntegrationStatus.NEEDS_REAUTH
        }

        target_providers: list[str]
        if req_provider == "auto":
            if not connected_rows:
                if reauth_rows:
                    names = "、".join(_provider_display_name(p) for p in sorted(reauth_rows))
                    return _error_command(
                        "needs_reauth",
                        f"你的{names}授权需要重新连接，请前往「设置 → 集成」（{_SETTINGS_INTEGRATIONS_PATH}）完成重新授权后再试。",
                        tool_call_id,
                        settings_path=_SETTINGS_INTEGRATIONS_PATH,
                        providers=sorted(reauth_rows),
                    )
                not_ready_cmd = _provider_not_ready_command(enabled_providers, tool_call_id)
                if not_ready_cmd is not None:
                    return not_ready_cmd
                summary_map = get_connector_providers_summary()
                ready_providers = [
                    p
                    for p in enabled_providers
                    if is_connector_service_ready(summary_map.get(p), "mail")
                ] or enabled_providers
                avail_names = "或".join(_provider_display_name(p) for p in ready_providers)
                return _error_command(
                    "not_connected",
                    f"你尚未连接个人邮箱。前往「设置 → 集成」（{_SETTINGS_INTEGRATIONS_PATH}）连接{avail_names}后，即可在私密对话或个人自动任务中查看邮件。",
                    tool_call_id,
                    settings_path=_SETTINGS_INTEGRATIONS_PATH,
                    available_providers=ready_providers,
                )
            if len(connected_rows) == 1:
                target_providers = [next(iter(connected_rows.keys()))]
            elif act == "list_folders":
                target_providers = [p for p in ("feishu", "google") if p in connected_rows]
            else:
                return _tool_command(
                    {
                        "ok": False,
                        "needs_provider_choice": True,
                        "available_providers": sorted(connected_rows.keys()),
                        "message": (
                            "你同时连接了飞书邮箱和 Gmail，请先明确指定要在哪个邮箱执行此操作"
                            "（feishu 或 google），再重新调用。"
                        ),
                    },
                    tool_call_id,
                )
        else:
            if req_provider not in connected_rows:
                if req_provider in reauth_rows:
                    return _error_command(
                        "needs_reauth",
                        f"你的{_provider_display_name(req_provider)}授权需要重新连接，请前往「设置 → 集成」（{_SETTINGS_INTEGRATIONS_PATH}）完成重新授权后再试。",
                        tool_call_id,
                        settings_path=_SETTINGS_INTEGRATIONS_PATH,
                        provider=req_provider,
                    )
                not_ready_cmd = _provider_not_ready_command([req_provider], tool_call_id)
                if not_ready_cmd is not None:
                    return not_ready_cmd
                return _error_command(
                    "not_connected",
                    f"你尚未连接{_provider_display_name(req_provider)}。前往「设置 → 集成」（{_SETTINGS_INTEGRATIONS_PATH}）完成连接后即可使用。",
                    tool_call_id,
                    settings_path=_SETTINGS_INTEGRATIONS_PATH,
                    provider=req_provider,
                )
            target_providers = [req_provider]

        # Complete per-provider purge-fence pre-check for any additional resolved providers
        for p in target_providers:
            if p == precheck_provider:
                continue
            try:
                await verify_personal_integration_surface(
                    config,
                    provider=p,
                    service="mail",
                    record_touch_now=False,
                )
            except PersonalSurfaceDeniedError as exc:
                return _error_command(
                    exc.code,
                    exc.message,
                    tool_call_id,
                    retry_later=exc.is_purge_wait,
                )

        # Open a request-scoped reusable httpx.AsyncClient only if any targeted provider
        # uses a real client (never opens httpx when test doubles are injected).
        need_feishu_http = "feishu" in target_providers and feishu_client is None
        need_google_http = "google" in target_providers and google_client is None
        owned_http: httpx.AsyncClient | None = (
            httpx.AsyncClient(timeout=_MAIL_HTTP_TIMEOUT)
            if (need_feishu_http or need_google_http)
            else None
        )

        try:
            f_cli: FeishuPersonalMailClientProtocol = (
                feishu_client
                if feishu_client is not None
                else FeishuPersonalMailClient(http_client=owned_http)
            )
            g_cli: GmailPersonalMailClientProtocol = (
                google_client
                if google_client is not None
                else GmailPersonalMailClient(http_client=owned_http)
            )

            # --------------------------------------------------------------
            # ACTION 1: list_folders
            # --------------------------------------------------------------
            if act == "list_folders":
                folders_out: list[dict[str, Any]] = []
                errors_by_provider: dict[str, str] = {}
                auth_err_cmd: Command | None = None
                for p in target_providers:
                    try:
                        tok = await ensure_fresh_access_token(
                            caller_user_id,
                            p,
                            "mail",
                            min_remaining_seconds=600,
                            required_scopes=_required_scopes_for(p),
                        )
                        await verify_personal_integration_surface(
                            config,
                            provider=p,
                            service="mail",
                            auth_epoch=tok.auth_epoch,
                            provider_account_id=tok.provider_account_id,
                            expected_auth_epoch=tok.auth_epoch,
                            expected_provider_account_id=tok.provider_account_id,
                            record_touch_now=True,
                        )
                        if p == "feishu":
                            raw_folders = await f_cli.list_folders(access_token=tok.access_token)
                            folders_out.extend(_build_feishu_folder_paths(raw_folders))
                        else:
                            raw_labels = await g_cli.list_labels(access_token=tok.access_token)
                            for lb in raw_labels:
                                folders_out.append(
                                    {
                                        "id": str(lb.get("id") or ""),
                                        "name": str(lb.get("name") or lb.get("id") or ""),
                                        "provider": "google",
                                        **({"type": lb["type"]} if lb.get("type") else {}),
                                    }
                                )
                    except PersonalSurfaceDeniedError as exc:
                        return _error_command(
                            exc.code,
                            exc.message,
                            tool_call_id,
                            retry_later=exc.is_purge_wait,
                        )
                    except (
                        MissingRequiredScopesError,
                        IntegrationNeedsReauthError,
                        IntegrationNotConnectedError,
                    ) as exc:
                        errors_by_provider[p] = str(exc)
                        if len(target_providers) == 1:
                            auth_err_cmd = _auth_error_command(
                                exc, provider=p, tool_call_id=tool_call_id
                            )
                    except (FeishuMailAPIError, GmailAPIError) as exc:
                        errors_by_provider[p] = str(exc)
                        if len(target_providers) == 1:
                            auth_err_cmd = _api_error_command(
                                exc, provider=p, tool_call_id=tool_call_id
                            )
                    except PersonalIntegrationError as exc:
                        errors_by_provider[p] = str(exc)

                if auth_err_cmd is not None:
                    return auth_err_cmd
                if not folders_out and errors_by_provider:
                    return _error_command(
                        "mail_read_failed",
                        "读取邮箱文件夹列表失败：" + "；".join(errors_by_provider.values()),
                        tool_call_id,
                        errors=errors_by_provider,
                    )
                return _tool_command(
                    await _attach_persisted_notice(
                        thread_id,
                        {
                            "ok": True,
                            "action": "list_folders",
                            "providers": target_providers,
                            "folders": folders_out,
                            "count": len(folders_out),
                            **(
                                {"partial_errors": errors_by_provider}
                                if errors_by_provider
                                else {}
                            ),
                        },
                    ),
                    tool_call_id,
                )

            # --------------------------------------------------------------
            # ACTION 2: search_messages
            # --------------------------------------------------------------
            p = target_providers[0]
            if act == "search_messages":
                try:
                    tok = await ensure_fresh_access_token(
                        caller_user_id,
                        p,
                        "mail",
                        min_remaining_seconds=600,
                        required_scopes=_required_scopes_for(p),
                    )
                    await verify_personal_integration_surface(
                        config,
                        provider=p,
                        service="mail",
                        auth_epoch=tok.auth_epoch,
                        provider_account_id=tok.provider_account_id,
                        expected_auth_epoch=tok.auth_epoch,
                        expected_provider_account_id=tok.provider_account_id,
                        record_touch_now=True,
                    )

                    if p == "feishu":
                        deadline = time.monotonic() + _FEISHU_SCAN_TIMEOUT_SECONDS
                        folder_clean = str(folder or "").strip()
                        if not folder_clean or folder_clean.upper() == "INBOX":
                            resolved_folder = {"id": "INBOX", "name": "INBOX"}
                        else:
                            rem = deadline - time.monotonic()
                            if rem <= 0:
                                return _tool_command(
                                    await _attach_persisted_notice(
                                        thread_id,
                                        {
                                            "ok": True,
                                            "action": "search_messages",
                                            "provider": "feishu",
                                            "folder": None,
                                            "timezone": tz_name,
                                            "count": 0,
                                            "scanned_count": 0,
                                            "scan_truncated": True,
                                            "messages": [],
                                            "truncation_notice": (
                                                "已达飞书邮箱单次扫描上限（最多 100 封或 30 秒），结果可能仅覆盖部分时间范围；"
                                                "请缩小时间范围（如调近 since）或指定更具体的文件夹（folder）后重试。"
                                            ),
                                        },
                                    ),
                                    tool_call_id,
                                )
                            try:
                                all_folders = await asyncio.wait_for(
                                    f_cli.list_folders(access_token=tok.access_token),
                                    timeout=rem,
                                )
                            except TimeoutError:
                                return _tool_command(
                                    await _attach_persisted_notice(
                                        thread_id,
                                        {
                                            "ok": True,
                                            "action": "search_messages",
                                            "provider": "feishu",
                                            "folder": None,
                                            "timezone": tz_name,
                                            "count": 0,
                                            "scanned_count": 0,
                                            "scan_truncated": True,
                                            "messages": [],
                                            "truncation_notice": (
                                                "已达飞书邮箱单次扫描上限（最多 100 封或 30 秒），结果可能仅覆盖部分时间范围；"
                                                "请缩小时间范围（如调近 since）或指定更具体的文件夹（folder）后重试。"
                                            ),
                                        },
                                    ),
                                    tool_call_id,
                                )
                            resolved_folder, folder_err = _resolve_feishu_folder_choice(
                                folder_clean, all_folders
                            )
                            if folder_err is not None:
                                err_code, err_msg, err_extra = folder_err
                                return _error_command(
                                    err_code,
                                    err_msg,
                                    tool_call_id,
                                    provider="feishu",
                                    **err_extra,
                                )
                        assert resolved_folder is not None

                        if since_ms is not None:
                            eff_since_ms = since_ms
                        elif until_ms is not None:
                            default_since = int(
                                (
                                    datetime.now(UTC) - timedelta(days=_FEISHU_DEFAULT_LOOKBACK_DAYS)
                                ).timestamp()
                                * 1000
                            )
                            eff_since_ms = min(
                                default_since,
                                until_ms - (_FEISHU_DEFAULT_LOOKBACK_DAYS * 86_400 * 1000),
                            )
                        else:
                            eff_since_ms = int(
                                (
                                    datetime.now(UTC) - timedelta(days=_FEISHU_DEFAULT_LOOKBACK_DAYS)
                                ).timestamp()
                                * 1000
                            )

                        sem = asyncio.Semaphore(_FETCH_CONCURRENCY)
                        matched: list[dict[str, Any]] = []
                        scanned_count = 0
                        consecutive_older = 0
                        reached_since_bound = False
                        scan_truncated = False
                        page_token: str | None = None

                        async def _fetch_feishu_one(mid: str) -> dict[str, Any] | None | object:
                            async with sem:
                                rem = deadline - time.monotonic()
                                if rem <= 0:
                                    return _TIMED_OUT
                                for attempt in range(_FEISHU_RATE_LIMIT_RETRIES + 1):
                                    rem = deadline - time.monotonic()
                                    if rem <= 0:
                                        return _TIMED_OUT
                                    try:
                                        return await asyncio.wait_for(
                                            f_cli.get_message(
                                                access_token=tok.access_token,
                                                message_id=mid,
                                            ),
                                            timeout=rem,
                                        )
                                    except TimeoutError:
                                        return _TIMED_OUT
                                    except FeishuMailAPIError as fetch_exc:
                                        if fetch_exc.status_code == 404:
                                            return None
                                        if (
                                            getattr(fetch_exc, "code", None) == _FEISHU_RATE_LIMIT_CODE
                                            and attempt < _FEISHU_RATE_LIMIT_RETRIES
                                        ):
                                            await asyncio.sleep(min(0.5 * (2**attempt), max(0.0, deadline - time.monotonic())))
                                            continue
                                        raise
                                return _TIMED_OUT

                        while scanned_count < _FEISHU_MAX_SCAN_MESSAGES:
                            rem = deadline - time.monotonic()
                            if rem <= 0:
                                scan_truncated = True
                                break
                            remaining_budget = _FEISHU_MAX_SCAN_MESSAGES - scanned_count
                            req_page_size = min(_FEISHU_PAGE_SIZE, remaining_budget)
                            try:
                                page = await asyncio.wait_for(
                                    f_cli.list_messages(
                                        access_token=tok.access_token,
                                        folder_id=resolved_folder["id"],
                                        only_unread=False,
                                        page_size=req_page_size,
                                        page_token=page_token,
                                    ),
                                    timeout=rem,
                                )
                            except TimeoutError:
                                scan_truncated = True
                                break

                            raw_ids = list(page.get("items") or [])
                            if not raw_ids:
                                break

                            batch_ids = raw_ids[:remaining_budget]
                            clipped_within_page = len(raw_ids) > len(batch_ids)
                            fetched_list = await asyncio.gather(
                                *(_fetch_feishu_one(mid) for mid in batch_ids)
                            )

                            page_timed_out = False
                            for raw_msg in fetched_list:
                                if raw_msg is _TIMED_OUT:
                                    page_timed_out = True
                                    continue
                                scanned_count += 1
                                if raw_msg is None:
                                    continue
                                parsed = parse_feishu_mail_message(raw_msg)
                                msg_ts = parsed.get("internal_date_ms")
                                if until_ms is not None and msg_ts is not None and msg_ts > until_ms:
                                    consecutive_older = 0
                                    continue
                                if msg_ts is not None and msg_ts < eff_since_ms:
                                    consecutive_older += 1
                                    if consecutive_older >= _FEISHU_CONSECUTIVE_OLDER_STOP:
                                        reached_since_bound = True
                                        break
                                    continue
                                consecutive_older = 0

                                if not _matches_sender(
                                    parsed["sender_candidates"],
                                    sender,
                                    sender_emails=parsed.get("sender_emails"),
                                ):
                                    continue
                                if not _matches_subject(parsed["subject"], subject_contains):
                                    continue

                                matched.append(
                                    _format_message_item(
                                        parsed,
                                        tz=tz_info,
                                        max_body_chars=_SEARCH_BODY_MAX_CHARS,
                                        max_links=_SEARCH_LINKS_MAX,
                                        include_details=False,
                                    )
                                )
                                if len(matched) >= clamped_limit:
                                    break

                            if page_timed_out:
                                scan_truncated = True
                                break
                            if len(matched) >= clamped_limit or reached_since_bound:
                                break

                            has_more = bool(page.get("has_more"))
                            next_tok = str(page.get("page_token") or "").strip() or None
                            if scanned_count >= _FEISHU_MAX_SCAN_MESSAGES:
                                if has_more or clipped_within_page:
                                    scan_truncated = True
                                break
                            if not has_more or not next_tok:
                                break
                            page_token = next_tok

                        res_payload: dict[str, Any] = {
                            "ok": True,
                            "action": "search_messages",
                            "provider": "feishu",
                            "folder": resolved_folder,
                            "timezone": tz_name,
                            "count": len(matched),
                            "scanned_count": scanned_count,
                            "scan_truncated": scan_truncated,
                            "messages": matched,
                        }
                        if scan_truncated:
                            res_payload["truncation_notice"] = (
                                "已达飞书邮箱单次扫描上限（最多 100 封或 30 秒），结果可能仅覆盖部分时间范围；"
                                "请缩小时间范围（如调近 since）或指定更具体的文件夹（folder）后重试。"
                            )
                        return _tool_command(
                            await _attach_persisted_notice(thread_id, res_payload),
                            tool_call_id,
                        )

                    # Google Gmail native search
                    folder_clean = str(folder or "").strip()
                    resolved_label: dict[str, str] | None = None
                    label_ids: list[str] | None = None
                    if folder_clean:
                        upper_folder = folder_clean.upper()
                        if upper_folder in _GMAIL_SYSTEM_LABELS:
                            resolved_label = {"id": upper_folder, "name": upper_folder}
                            label_ids = [upper_folder]
                        else:
                            all_labels = await g_cli.list_labels(access_token=tok.access_token)
                            resolved_label, label_err = _resolve_google_label_choice(
                                folder_clean, all_labels
                            )
                            if label_err is not None:
                                err_code, err_msg, err_extra = label_err
                                return _error_command(
                                    err_code,
                                    err_msg,
                                    tool_call_id,
                                    provider="google",
                                    **err_extra,
                                )
                            assert resolved_label is not None
                            label_ids = [resolved_label["id"]]

                    gmail_q = _build_gmail_search_query(
                        sender=sender,
                        subject_contains=subject_contains,
                        since_ms=since_ms,
                        until_ms=until_ms,
                    )
                    sem = asyncio.Semaphore(_FETCH_CONCURRENCY)
                    matched_google: list[dict[str, Any]] = []
                    scanned_google = 0
                    google_page_token: str | None = None
                    has_more_google = False

                    async def _fetch_google_one(mid: str) -> dict[str, Any] | None:
                        async with sem:
                            try:
                                return await g_cli.get_message(
                                    access_token=tok.access_token,
                                    message_id=mid,
                                    format="full",
                                )
                            except GmailAPIError as fetch_exc:
                                if fetch_exc.is_not_found:
                                    return None
                                raise

                    include_spam_trash = bool(
                        resolved_label and resolved_label["id"].upper() in ("SPAM", "TRASH")
                    )

                    # Initial page + at most 1 backfill page when second-level boundary filters some out
                    for _page_idx in range(2):
                        page = await g_cli.list_messages(
                            access_token=tok.access_token,
                            query=gmail_q,
                            label_ids=label_ids,
                            max_results=clamped_limit,
                            page_token=google_page_token,
                            include_spam_trash=include_spam_trash,
                        )
                        ids = list(page.get("items") or [])
                        has_more_google = bool(page.get("has_more"))
                        google_page_token = str(page.get("next_page_token") or "").strip() or None
                        if not ids:
                            break
                        fetched = await asyncio.gather(*(_fetch_google_one(mid) for mid in ids))
                        for raw_msg in fetched:
                            scanned_google += 1
                            if raw_msg is None:
                                continue
                            parsed = (
                                normalize_gmail_message(raw_msg)
                                if "payload" in raw_msg
                                else dict(raw_msg)
                            )
                            msg_ts = parsed.get("internal_date_ms")
                            if since_ms is not None and msg_ts is not None and msg_ts < since_ms:
                                continue
                            if until_ms is not None and msg_ts is not None and msg_ts > until_ms:
                                continue
                            if not _matches_sender(
                                parsed.get("sender_candidates")
                                or [
                                    str(parsed.get("sender") or ""),
                                    str(parsed.get("sender_email") or ""),
                                ],
                                sender,
                                sender_emails=parsed.get("sender_emails"),
                            ):
                                continue
                            if not _matches_subject(
                                str(parsed.get("subject") or ""), subject_contains
                            ):
                                continue
                            matched_google.append(
                                _format_message_item(
                                    parsed,
                                    tz=tz_info,
                                    max_body_chars=_SEARCH_BODY_MAX_CHARS,
                                    max_links=_SEARCH_LINKS_MAX,
                                    include_details=False,
                                )
                            )
                            if len(matched_google) >= clamped_limit:
                                break
                        if (
                            len(matched_google) >= clamped_limit
                            or not has_more_google
                            or not google_page_token
                        ):
                            break

                    return _tool_command(
                        await _attach_persisted_notice(
                            thread_id,
                            {
                                "ok": True,
                                "action": "search_messages",
                                "provider": "google",
                                "folder": resolved_label,
                                "timezone": tz_name,
                                "count": len(matched_google),
                                "scanned_count": scanned_google,
                                "scan_truncated": False,
                                "messages": matched_google,
                            },
                        ),
                        tool_call_id,
                    )
                except PersonalSurfaceDeniedError as exc:
                    return _error_command(
                        exc.code,
                        exc.message,
                        tool_call_id,
                        retry_later=exc.is_purge_wait,
                    )
                except (
                    MissingRequiredScopesError,
                    IntegrationNeedsReauthError,
                    IntegrationNotConnectedError,
                ) as exc:
                    return _auth_error_command(exc, provider=p, tool_call_id=tool_call_id)
                except (FeishuMailAPIError, GmailAPIError) as exc:
                    return _api_error_command(exc, provider=p, tool_call_id=tool_call_id)
                except PersonalIntegrationError as exc:
                    return _error_command("mail_read_failed", str(exc), tool_call_id, provider=p)

            # --------------------------------------------------------------
            # ACTION 3: read_message
            # --------------------------------------------------------------
            assert cleaned_message_id is not None
            try:
                tok = await ensure_fresh_access_token(
                    caller_user_id,
                    p,
                    "mail",
                    min_remaining_seconds=600,
                    required_scopes=_required_scopes_for(p),
                )
                await verify_personal_integration_surface(
                    config,
                    provider=p,
                    service="mail",
                    auth_epoch=tok.auth_epoch,
                    provider_account_id=tok.provider_account_id,
                    expected_auth_epoch=tok.auth_epoch,
                    expected_provider_account_id=tok.provider_account_id,
                    record_touch_now=True,
                )
                if p == "feishu":
                    raw_msg = await f_cli.get_message(
                        access_token=tok.access_token,
                        message_id=cleaned_message_id,
                    )
                    parsed = parse_feishu_mail_message(raw_msg)
                else:
                    raw_msg = await g_cli.get_message(
                        access_token=tok.access_token,
                        message_id=cleaned_message_id,
                        format="full",
                    )
                    parsed = (
                        normalize_gmail_message(raw_msg)
                        if "payload" in raw_msg
                        else dict(raw_msg)
                    )
                formatted = _format_message_item(
                    parsed,
                    tz=tz_info,
                    max_body_chars=_READ_BODY_MAX_CHARS,
                    max_links=_READ_LINKS_MAX,
                    include_details=True,
                )
                return _tool_command(
                    await _attach_persisted_notice(
                        thread_id,
                        {
                            "ok": True,
                            "action": "read_message",
                            "provider": p,
                            "timezone": tz_name,
                            "message": formatted,
                        },
                    ),
                    tool_call_id,
                )
            except PersonalSurfaceDeniedError as exc:
                return _error_command(
                    exc.code,
                    exc.message,
                    tool_call_id,
                    retry_later=exc.is_purge_wait,
                )
            except (
                MissingRequiredScopesError,
                IntegrationNeedsReauthError,
                IntegrationNotConnectedError,
            ) as exc:
                return _auth_error_command(exc, provider=p, tool_call_id=tool_call_id)
            except (FeishuMailAPIError, GmailAPIError) as exc:
                return _api_error_command(
                    exc,
                    provider=p,
                    tool_call_id=tool_call_id,
                    not_found_as_message_missing=True,
                )
            except PersonalIntegrationError as exc:
                return _error_command("mail_read_failed", str(exc), tool_call_id, provider=p)
        finally:
            if owned_http is not None:
                await owned_http.aclose()

    return [dalton_mail]


__all__ = [
    "create_mail_tools",
]
