"""Authorization, delivery-plan loading, and ``dalton_channel_deliveries`` claims for data tasks.

Authorizes ``(run_id, target)`` strictly from persisted data-task state, owner preferences,
dedicated Dalton application bindings, and current group access, sharing ``dalton_channel_deliveries``
as the single authoritative platform-send ledger without manufacturing conversation or automation rows.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
import json
import logging
import re
import time
from typing import Any, Literal
from uuid import uuid4

from psycopg.rows import dict_row

from src.dalton.data_jobs.container_runner import (
    DataTaskPathMap,
    build_path_map,
    read_validated_run_json_metadata,
)
from src.dalton.data_jobs.notification_payloads import (
    DataTaskArtifactError,
    DataTaskArtifactNotFoundError,
    DataTaskDeliveryItem,
    DataTaskNotificationError,
    ResolvedDataTaskPlan,
    ValidatedArtifactBytes,
    build_data_task_delivery_plan,
    etf_discord_mirror_plan_target,
    normalize_run_uuid,
    read_validated_run_artifact,
)
from src.dalton.data_jobs.runner_wrapper import (
    extract_last_json_object,
    resolve_task_payload_source,
)
from src.dalton.data_jobs.safe_fs import SafeFsError
from src.dalton.data_jobs.scheduler import build_data_task_notify_automation
from src.dalton.database.channel_gateway import (
    _lock_weixin_account_for_key_share_in_tx,
    _verify_group_target_deliverable,
)
from src.dalton.llm.model_prefs import resolve_dalton_notify_targets
from src.dalton.notify.channel_transport import UNCERTAIN_NOTIFY_ERROR_CODES
from src.dalton.notify.dispatch import evaluate_user_notify_eligibility
from src.dalton.settings import get_dalton_settings
from src.server.database.home_workspace import get_home_workspace_id
from src.server.database.pool import get_db_connection

logger = logging.getLogger(__name__)

FEISHU_CHAT_ID_RE = re.compile(r"^oc_[A-Za-z0-9_-]{3,128}$")
FEISHU_OPEN_ID_RE = re.compile(r"^ou_[A-Za-z0-9_-]{3,128}$")
DISCORD_SNOWFLAKE_RE = re.compile(r"^[0-9]{5,32}$")
DISCORD_CHANNEL_SNOWFLAKE_RE = re.compile(r"^[0-9]{17,20}$")
DISCORD_MAX_SNOWFLAKE_INT = (1 << 64) - 1
WEIXIN_USER_ID_RE = re.compile(r"^[^\s:]{1,255}$")
SUPPORTED_NOTIFY_PLATFORMS: frozenset[str] = frozenset({"feishu", "discord", "weixin"})


def is_valid_discord_channel_snowflake(raw: str | None) -> bool:
    """True when ``raw`` is a 17-20 digit Discord snowflake strictly below 2^64."""
    cleaned = str(raw or "").strip()
    if not DISCORD_CHANNEL_SNOWFLAKE_RE.fullmatch(cleaned):
        return False
    return int(cleaned) <= DISCORD_MAX_SNOWFLAKE_INT


@dataclass(frozen=True)
class AuthorizedDataTaskTarget:
    """Verified run, owner, recipient, and delivery plan inside a DB transaction."""

    allowed: bool
    deny_status: str = "failed"  # "failed" | "skipped"
    deny_code: str = "not_allowed"
    deny_message: str = ""
    run_id: str = ""
    job_key: str = ""
    owner_user_id: str = ""
    owner_platform_user_id: str | None = None
    platform: str = ""
    target_kind: str = ""  # "dm" | "group"
    requested_target: str = ""
    canonical_target_address: str = ""
    recipient_id: str = ""
    plan: ResolvedDataTaskPlan | None = None
    create_outer_row: bool = True
    thread_id: str | None = None
    workspace_id: str | None = None
    ops_notify_source: bool = False
    is_failure_alert: bool = False
    outer_channel: str = ""


def build_data_task_item_delivery_key(
    *,
    run_id: str,
    platform: str,
    recipient_id: str,
    item_index: int,
    key_scope: str | None = None,
) -> str:
    """Construct the deterministic ``dalton_channel_deliveries`` key for one ordered report item."""
    norm_run_id = normalize_run_uuid(run_id)
    cleaned_platform = str(platform or "").strip().lower()
    cleaned_recipient = str(recipient_id or "").strip()
    cleaned_scope = str(key_scope or "").strip()
    if cleaned_scope:
        return (
            f"data_task:{norm_run_id}:{cleaned_platform}:{cleaned_recipient}"
            f":{cleaned_scope}:item:{int(item_index)}"
        )
    return f"data_task:{norm_run_id}:{cleaned_platform}:{cleaned_recipient}:item:{int(item_index)}"


def discord_channel_is_guild_text(channel: Mapping[str, Any] | None) -> bool:
    """True only for a guild text channel (type 0) or announcement channel (type 5).

    DM (type 1), group DM (type 3), threads, and a missing ``guild_id`` are rejected.
    """
    if not isinstance(channel, Mapping):
        return False
    raw_type = channel.get("type")
    if isinstance(raw_type, bool) or not isinstance(raw_type, int):
        return False
    guild_id = str(channel.get("guild_id") or "").strip()
    return raw_type in (0, 5) and bool(guild_id)


def _fetch_discord_channel_sync(channel_id: str, token: str) -> dict[str, Any]:
    import urllib.request

    url = f"https://discord.com/api/v10/channels/{channel_id}"
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bot {token}",
            "User-Agent": "DaltonDataTasks",
        },
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("discord channel payload is not an object")
    return payload


async def lookup_discord_guild_text_channel(
    channel_id: str,
) -> tuple[bool, str | None, str | None]:
    """Check a ``discord:channel:`` id and return ``(ok, err, channel_name)`` in one lookup.

    The gateway holds ``DALTON_DISCORD_BOT_TOKEN`` and checks the same rule in
    ``checkTargetLive`` before every send. When the backend has no token, this
    returns ``(True, None, None)`` so authorization is not failed closed ahead of that check.
    """
    from src.dalton.deployment_credentials import get_credential_group

    discord_group = get_credential_group("discord_bot")
    token = discord_group.values.get("DALTON_DISCORD_BOT_TOKEN", "").strip()
    if not token:
        return True, None, None
    cleaned_id = str(channel_id or "").strip()
    if not DISCORD_SNOWFLAKE_RE.match(cleaned_id):
        return False, "Discord channel id is not a snowflake.", None
    try:
        payload = await asyncio.to_thread(_fetch_discord_channel_sync, cleaned_id, token)
    except Exception as exc:
        logger.warning("Discord channel lookup failed for %s: %s", cleaned_id, exc)
        return False, "Discord channel lookup failed.", None
    if discord_channel_is_guild_text(payload):
        raw_name = str(payload.get("name") or "").strip()
        return True, None, raw_name or None
    return False, "Discord channel target must be a guild text channel.", None


async def verify_discord_channel_is_guild_text(channel_id: str) -> tuple[bool, str | None]:
    """Check a ``discord:channel:`` id when this process has the bot token."""
    ok, err, _name = await lookup_discord_guild_text_channel(channel_id)
    return ok, err


def _requested_target_is_snapshotted_etf_mirror(run_row: Mapping[str, Any], cleaned_target: str) -> bool:
    """True when ``cleaned_target`` is this run's snapshotted ETF Discord copy."""
    outbox = run_row.get("outbox_payload")
    if isinstance(outbox, str) and outbox.strip():
        try:
            outbox = json.loads(outbox)
        except ValueError:
            return False
    if not isinstance(outbox, Mapping):
        return False
    spec = outbox.get("delivery_writeback")
    if not isinstance(spec, Mapping) or spec.get("kind") != "etf_discord_mirror":
        return False
    if spec.get("mirror_skipped") is True:
        return False
    targets = spec.get("targets")
    return isinstance(targets, list) and cleaned_target in targets


def _parse_requested_notify_target(raw_target: str) -> tuple[str, str, str] | None:
    """Parse ``raw_target`` into ``(platform, kind, raw_id)`` where ``kind`` is ``'dm'`` or ``'group'``."""
    cleaned = str(raw_target or "").strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return None
    if "://" in cleaned or "/" in cleaned or "\\" in cleaned or "\x00" in cleaned:
        return None

    parts = cleaned.split(":")
    if len(parts) < 2:
        return None
    platform = parts[0].strip().lower()
    if platform not in SUPPORTED_NOTIFY_PLATFORMS:
        return None

    if len(parts) == 2:
        second = parts[1].strip()
        if second == "@me":
            return (platform, "dm", "@me")
        if platform == "feishu" and FEISHU_CHAT_ID_RE.match(second):
            return ("feishu", "group", second)
        if platform == "discord" and DISCORD_SNOWFLAKE_RE.match(second):
            return ("discord", "group", second)
        return None

    if len(parts) == 3:
        subkind = parts[1].strip().lower()
        ident = parts[2].strip()
        if subkind == "user":
            if platform == "feishu" and FEISHU_OPEN_ID_RE.match(ident):
                return ("feishu", "dm", ident)
            if platform == "discord" and DISCORD_SNOWFLAKE_RE.match(ident):
                return ("discord", "dm", ident)
            if platform == "weixin" and WEIXIN_USER_ID_RE.match(ident):
                return ("weixin", "dm", ident)
            return None
        if subkind in ("chat", "channel", "group"):
            if platform == "feishu" and FEISHU_CHAT_ID_RE.match(ident):
                return ("feishu", "group", ident)
            if platform == "discord" and DISCORD_SNOWFLAKE_RE.match(ident):
                return ("discord", "group", ident)
            return None
    return None


def _load_persisted_run_raw_outbox(
    run_id: str,
    job_key: str,
    *,
    db_outbox_payload: Any,
    log_tail: Any,
    path_map: DataTaskPathMap,
) -> dict[str, Any] | None:
    """Resolve persisted run outbox with database precedence over bounded `outbox.json` fallback.

    Valid database `outbox_payload` takes strict precedence and performs zero disk metadata reads.
    When absent, reads only `outbox.json` (never `frozen_manifest.json`) via bounded, non-blocking,
    symlink-rejecting descriptor checks.
    """
    if isinstance(db_outbox_payload, Mapping) and db_outbox_payload:
        return dict(db_outbox_payload)
    if isinstance(db_outbox_payload, str) and db_outbox_payload.strip():
        try:
            parsed = json.loads(db_outbox_payload)
            if isinstance(parsed, Mapping) and parsed:
                return dict(parsed)
            if not isinstance(parsed, Mapping):
                return {"text": db_outbox_payload.strip()}
        except ValueError:
            return {"text": db_outbox_payload.strip()}

    try:
        disk_outbox = read_validated_run_json_metadata(
            run_id,
            "outbox.json",
            path_map=path_map,
        )
    except SafeFsError as exc:
        raise DataTaskArtifactError(str(exc), code=exc.code) from exc

    if isinstance(disk_outbox, Mapping):
        if not disk_outbox:
            raise DataTaskArtifactError(
                "Run outbox.json object is empty",
                code="invalid_metadata",
            )
        return dict(disk_outbox)

    cleaned_key = str(job_key or "").strip()
    if cleaned_key == "quantum-ew-monitor" or resolve_task_payload_source(cleaned_key) == "stdout_text":
        tail_str = str(log_tail or "").strip()
        if tail_str:
            parsed_obj = extract_last_json_object(tail_str)
            if isinstance(parsed_obj, Mapping) and parsed_obj:
                return dict(parsed_obj)
            return {"text": tail_str}

    return None


async def _target_matches_effective_routes(
    *,
    cleaned_target: str,
    platform: str,
    target_kind: str,
    raw_ident: str,
    effective_targets: list[str],
) -> bool:
    if cleaned_target in effective_targets:
        return True
    if target_kind == "group":
        alt_chat = f"{platform}:chat:{raw_ident}"
        alt_short = f"{platform}:{raw_ident}"
        return alt_chat in effective_targets or alt_short in effective_targets
    if target_kind == "dm" and raw_ident == "@me":
        prefix = f"{platform}:user:"
        matched = [t for t in effective_targets if t.startswith(prefix)]
        return len(matched) == 1
    return False


def _report_resolver_kwargs(
    *,
    resolve_enabled_fn: Callable[[str | None], Awaitable[bool]] | None = None,
    resolve_overrides_fn: Callable[[str | None], Awaitable[dict[str, bool]]] | None = None,
    resolve_targets_fn: Callable[[str | None], Awaitable[list[str]]] | None = None,
    resolve_routes_fn: Callable[[str | None], Awaitable[dict[str, list[str]]]] | None = None,
    is_admin_fn: Callable[[str | None], Awaitable[bool]] | None = None,
) -> dict[str, Any]:
    """Forward only resolvers the caller supplied. Production uses the real ones."""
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


def _resolved_plan_from_report_items(
    *,
    run_id: str,
    job_key: str,
    items: Sequence[Any],
) -> ResolvedDataTaskPlan | None:
    """Build an in-memory native plan from saved report items. No artifact files."""
    built: list[DataTaskDeliveryItem] = []
    for raw in items:
        if not isinstance(raw, Mapping):
            return None
        kind = str(raw.get("kind") or "")
        try:
            index = int(raw.get("item_index"))
        except (TypeError, ValueError):
            return None
        if isinstance(raw.get("item_index"), bool):
            return None
        if kind == "feishu_card":
            card = raw.get("card")
            images = raw.get("images")
            if not isinstance(card, Mapping) or images not in (None, [], ()):
                return None
            if raw.get("artifact") not in (None, {}, []):
                return None
            built.append(
                DataTaskDeliveryItem(
                    item_index=index,
                    kind="feishu_card",
                    card=dict(card),
                    images=(),
                    artifact=None,
                )
            )
        elif kind == "text":
            text = raw.get("text")
            if not isinstance(text, str) or not text or raw.get("artifact") not in (None, {}, []):
                return None
            built.append(
                DataTaskDeliveryItem(
                    item_index=index,
                    kind="text",
                    text=text,
                    plain=True,
                )
            )
        else:
            return None
    if not built:
        return None
    return ResolvedDataTaskPlan(
        run_id=run_id,
        job_key=job_key,
        items=tuple(built),
        artifacts_by_id={},
    )


def _authorized_target_from_report(decision: Mapping[str, Any]) -> AuthorizedDataTaskTarget:
    """Map a saved-report decision onto the existing plan target. Never a data run."""
    if not decision.get("allowed"):
        return AuthorizedDataTaskTarget(
            allowed=False,
            deny_status=str(decision.get("deny_status") or "failed"),
            deny_code=str(decision.get("deny_code") or "not_allowed"),
            deny_message=str(decision.get("deny_message") or ""),
            create_outer_row=False,
        )
    plan = _resolved_plan_from_report_items(
        run_id=str(decision.get("run_id") or ""),
        job_key=str(decision.get("job_key") or ""),
        items=decision.get("items") or [],
    )
    if plan is None or not plan.run_id or not plan.job_key:
        return AuthorizedDataTaskTarget(
            allowed=False,
            deny_status="failed",
            deny_code="payload_invalid",
            deny_message="Saved report body is not a native card batch, text body, or failure text.",
            create_outer_row=False,
        )
    owner_platform_user_id = decision.get("owner_platform_user_id")
    if owner_platform_user_id is not None:
        owner_platform_user_id = str(owner_platform_user_id)
    payload_obj = decision.get("payload")
    payload_map = payload_obj if isinstance(payload_obj, Mapping) else {}
    thread_id = (
        str(
            decision.get("thread_id")
            or payload_map.get("conversation_thread_id")
            or payload_map.get("thread_id")
            or ""
        ).strip()
        or None
    )
    workspace_id = (
        str(
            decision.get("workspace_id")
            or payload_map.get("workspace_id")
            or ""
        ).strip()
        or None
    )
    return AuthorizedDataTaskTarget(
        allowed=True,
        run_id=plan.run_id,
        job_key=plan.job_key,
        owner_user_id=str(decision.get("owner_user_id") or ""),
        owner_platform_user_id=owner_platform_user_id,
        platform=str(decision.get("platform") or ""),
        target_kind=str(decision.get("target_kind") or ""),
        requested_target=str(decision.get("requested_target") or ""),
        canonical_target_address=str(decision.get("canonical_target_address") or ""),
        recipient_id=str(decision.get("recipient_id") or ""),
        plan=plan,
        create_outer_row=False,
        thread_id=thread_id,
        workspace_id=workspace_id,
        ops_notify_source=bool(decision.get("ops_notify_source")),
        is_failure_alert=bool(decision.get("is_failure_alert")),
        outer_channel=str(decision.get("outer_channel") or "").strip().lower(),
    )


async def _authorize_saved_report_in_tx(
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
) -> AuthorizedDataTaskTarget | None:
    """Return a report decision, or None when this execution saved no report."""
    from src.dalton.database.automation_reports import authorize_saved_report_target

    decision = await authorize_saved_report_target(
        cur,
        conn,
        execution_id=execution_id,
        target=target,
        delivery_source=delivery_source,
        **_report_resolver_kwargs(
            resolve_enabled_fn=resolve_enabled_fn,
            resolve_overrides_fn=resolve_overrides_fn,
            resolve_targets_fn=resolve_targets_fn,
            resolve_routes_fn=resolve_routes_fn,
            is_admin_fn=is_admin_fn,
        ),
    )
    if str(decision.get("scope") or "") != "report":
        return None
    return _authorized_target_from_report(decision)


async def _lock_saved_report_before_outer_identity(cur: Any, run_id: str) -> None:
    """Share-lock the task before the outer-identity lock when a report was saved."""
    from src.dalton.database.automation_reports import lock_saved_report_automation

    await lock_saved_report_automation(cur, run_id)


async def _authorize_run_and_target_in_tx(
    cur: Any,
    conn: Any,
    *,
    run_id: str,
    target: str,
    path_map: DataTaskPathMap | None = None,
    require_plan: bool = True,
    delivery_source: str | None = None,
    resolve_enabled_fn: Callable[[str | None], Awaitable[bool]] | None = None,
    resolve_overrides_fn: Callable[[str | None], Awaitable[dict[str, bool]]] | None = None,
    resolve_targets_fn: Callable[[str | None], Awaitable[list[str]]] | None = None,
    resolve_routes_fn: Callable[[str | None], Awaitable[dict[str, list[str]]]] | None = None,
    is_admin_fn: Callable[[str | None], Awaitable[bool]] | None = None,
) -> AuthorizedDataTaskTarget:
    if not get_dalton_settings().enabled:
        return AuthorizedDataTaskTarget(
            allowed=False,
            deny_status="skipped",
            deny_code="dalton_disabled",
            deny_message="Dalton notifications are disabled.",
        )

    try:
        norm_run_id = normalize_run_uuid(run_id)
    except DataTaskArtifactError as exc:
        return AuthorizedDataTaskTarget(
            allowed=False,
            deny_status="failed",
            deny_code=exc.code,
            deny_message=str(exc),
        )

    cleaned_target = str(target or "").strip()
    parsed_target = _parse_requested_notify_target(cleaned_target)
    if parsed_target is None:
        return AuthorizedDataTaskTarget(
            allowed=False,
            deny_status="failed",
            deny_code="invalid_target",
            deny_message="Target format or platform is not allowed for data-task notifications.",
        )
    platform, target_kind, raw_ident = parsed_target

    report_auth = await _authorize_saved_report_in_tx(
        cur,
        conn,
        execution_id=norm_run_id,
        target=cleaned_target,
        delivery_source=delivery_source,
        resolve_enabled_fn=resolve_enabled_fn,
        resolve_overrides_fn=resolve_overrides_fn,
        resolve_targets_fn=resolve_targets_fn,
        resolve_routes_fn=resolve_routes_fn,
        is_admin_fn=is_admin_fn,
    )
    if report_auth is not None:
        return report_auth

    await cur.execute(
        """
        SELECT r.run_id::text AS run_id,
               r.job_key,
               r.status,
               r.notify_status,
               r.outbox_payload,
               r.log_tail,
               d.job_key AS def_job_key,
               d.enabled AS task_enabled,
               d.notify_enabled AS task_notify_enabled,
               d.notify_storage_mode AS task_notify_storage_mode,
               d.notify_routes AS task_notify_routes
        FROM dalton_data_task_runs r
        LEFT JOIN dalton_data_task_defs d
          ON d.job_key = r.job_key
        WHERE r.run_id = %s::uuid
        """,
        (norm_run_id,),
    )
    run_row = await cur.fetchone()
    if not run_row:
        return AuthorizedDataTaskTarget(
            allowed=False,
            deny_status="failed",
            deny_code="run_not_found",
            deny_message="Data-task run does not exist.",
        )

    if not run_row.get("def_job_key"):
        return AuthorizedDataTaskTarget(
            allowed=False,
            deny_status="failed",
            deny_code="unknown_task",
            deny_message="Run does not belong to a registered data-task definition.",
        )

    job_key = str(run_row["job_key"]).strip()
    run_status = str(run_row.get("status") or "").strip().lower()
    failure_notify = False
    if run_status == "failed":
        raw_failure_outbox = run_row.get("outbox_payload")
        if isinstance(raw_failure_outbox, str) and raw_failure_outbox.strip():
            try:
                raw_failure_outbox = json.loads(raw_failure_outbox)
            except (TypeError, ValueError, json.JSONDecodeError):
                raw_failure_outbox = None
        if (
            isinstance(raw_failure_outbox, Mapping)
            and raw_failure_outbox.get("notify_on_failure") is True
        ):
            failure_notify = True
    if run_status != "succeeded" and not failure_notify:
        return AuthorizedDataTaskTarget(
            allowed=False,
            deny_status="failed",
            deny_code="run_not_succeeded",
            deny_message=f"Data-task run status is {run_status!r}, expected 'succeeded'.",
        )

    notify_status = str(run_row.get("notify_status") or "").strip().lower()
    if notify_status == "preview_only" or notify_status not in ("pending_dispatch", "dispatched"):
        code = "preview_run_forbidden" if notify_status in ("preview_only", "") else f"run_notify_{notify_status}"
        return AuthorizedDataTaskTarget(
            allowed=False,
            deny_status="failed",
            deny_code=code,
            deny_message="Run is a preview/trial execution or is not eligible for live notification dispatch.",
        )

    if not bool(run_row.get("task_enabled")):
        return AuthorizedDataTaskTarget(
            allowed=False,
            deny_status="skipped",
            deny_code="task_disabled",
            deny_message="Data task is currently disabled.",
        )
    if not bool(run_row.get("task_notify_enabled")):
        return AuthorizedDataTaskTarget(
            allowed=False,
            deny_status="skipped",
            deny_code="task_notify_disabled",
            deny_message="Notifications are disabled for this data task.",
        )

    from src.dalton.access_tiers import get_primary_admin_user_id

    owner_user_id = str((await get_primary_admin_user_id()) or "").strip()
    if not owner_user_id:
        return AuthorizedDataTaskTarget(
            allowed=False,
            deny_status="failed",
            deny_code="owner_unconfigured",
            deny_message="Data-task owner account is not configured.",
        )

    raw_task_routes = run_row.get("task_notify_routes")
    automation = build_data_task_notify_automation(
        job_key,
        notify_storage_mode=(
            str(run_row.get("task_notify_storage_mode") or "").strip() or None
        ),
        notify_enabled=bool(run_row.get("task_notify_enabled")),
        notify_routes=(
            list(raw_task_routes)
            if isinstance(raw_task_routes, (list, tuple))
            else None
        ),
    )
    allowed_prefs, skip_reason, effective_targets = await evaluate_user_notify_eligibility(
        owner_user_id,
        automation,
    )
    if not allowed_prefs:
        return AuthorizedDataTaskTarget(
            allowed=False,
            deny_status="skipped",
            deny_code=skip_reason or "toggle_off",
            deny_message="Current user notification preferences disable delivery for this task.",
        )

    if not await _target_matches_effective_routes(
        cleaned_target=cleaned_target,
        platform=platform,
        target_kind=target_kind,
        raw_ident=raw_ident,
        effective_targets=list(effective_targets or []),
    ) and not _requested_target_is_snapshotted_etf_mirror(run_row, cleaned_target):
        return AuthorizedDataTaskTarget(
            allowed=False,
            deny_status="skipped",
            deny_code="target_not_routed",
            deny_message="Requested target is not authorized by the task's current notification route.",
        )

    bound_platform_uid: str | None = None
    if target_kind == "dm":
        # Resolve dedicated Dalton app binding for owner_user_id on `platform`
        if platform == "weixin":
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
        resolved_uid = str(id_row.get("platform_user_id") or "").strip() if id_row else ""
        if not resolved_uid:
            return AuthorizedDataTaskTarget(
                allowed=False,
                deny_status="failed",
                deny_code="not_linked",
                deny_message=f"Owner account has no dedicated Dalton {platform} binding.",
            )
        bound_platform_uid = resolved_uid

        if platform == "feishu":
            if raw_ident != "@me" and raw_ident != bound_platform_uid:
                # Never reuse another user's Dalton open_id or a foreign Feishu app's open_id!
                await cur.execute(
                    """
                    SELECT user_id
                    FROM dalton_channel_identities
                    WHERE platform = 'feishu' AND platform_user_id = %s
                    """,
                    (raw_ident,),
                )
                other_row = await cur.fetchone()
                if other_row and str(other_row.get("user_id") or "").strip() != owner_user_id:
                    return AuthorizedDataTaskTarget(
                        allowed=False,
                        deny_status="failed",
                        deny_code="cross_user_target",
                        deny_message="Target belongs to a different Dalton user.",
                    )
                personal_targets = await resolve_dalton_notify_targets(owner_user_id)
                feishu_personal = [t for t in personal_targets if t.startswith("feishu:user:")]
                if (
                    f"feishu:user:{bound_platform_uid}" in feishu_personal
                    or len(feishu_personal) != 1
                    or feishu_personal[0] != cleaned_target
                ):
                    return AuthorizedDataTaskTarget(
                        allowed=False,
                        deny_status="failed",
                        deny_code="cross_user_target",
                        deny_message="Feishu personal target does not match owner's dedicated app binding.",
                    )
            canonical_target_address = "feishu:@me"
            recipient_id = bound_platform_uid
        elif platform == "weixin":
            if raw_ident != "@me" and raw_ident != bound_platform_uid:
                return AuthorizedDataTaskTarget(
                    allowed=False,
                    deny_status="failed",
                    deny_code="cross_user_target",
                    deny_message="Weixin personal target does not match owner's active Weixin account.",
                )
            canonical_target_address = "weixin:@me"
            recipient_id = bound_platform_uid
        else:
            # Discord user snowflake IDs are global across Discord apps; require exact owner match.
            if raw_ident != "@me" and raw_ident != bound_platform_uid:
                return AuthorizedDataTaskTarget(
                    allowed=False,
                    deny_status="failed",
                    deny_code="cross_user_target",
                    deny_message="Discord personal target does not match owner's bound Discord account.",
                )
            canonical_target_address = "discord:@me"
            recipient_id = bound_platform_uid
    else:
        canonical_target_address = f"{platform}:{raw_ident}"
        # Discord channel targets are guild text channels, not Feishu group bindings.
        # Personal Discord targets stay on the DM branch above.
        if platform == "discord":
            ok_channel, channel_err = await verify_discord_channel_is_guild_text(raw_ident)
            if not ok_channel:
                return AuthorizedDataTaskTarget(
                    allowed=False,
                    deny_status="failed",
                    deny_code="not_allowed",
                    deny_message=channel_err or "Discord channel target must be a guild text channel.",
                )
        else:
            ok_group, group_err, _ = await _verify_group_target_deliverable(
                cur,
                user_id=owner_user_id,
                platform=platform,
                chat_address=canonical_target_address,
                conn=conn,
            )
            if not ok_group:
                return AuthorizedDataTaskTarget(
                    allowed=False,
                    deny_status="failed",
                    deny_code="not_allowed",
                    deny_message=group_err or "Group chat is not bound or accessible in Dalton channel settings.",
                )
        recipient_id = raw_ident

    resolved_plan: ResolvedDataTaskPlan | None = None
    if require_plan:
        paths = path_map or build_path_map()
        try:
            raw_outbox = _load_persisted_run_raw_outbox(
                norm_run_id,
                job_key,
                db_outbox_payload=run_row.get("outbox_payload"),
                log_tail=run_row.get("log_tail"),
                path_map=paths,
            )
            resolved_plan = build_data_task_delivery_plan(
                run_id=norm_run_id,
                job_key=job_key,
                raw_outbox=raw_outbox,
                run_artifacts_dir=paths.backend_run_artifacts_dir(norm_run_id),
                delivery_platform=platform,
                delivery_target=cleaned_target,
            )
        except DataTaskNotificationError as exc:
            return AuthorizedDataTaskTarget(
                allowed=False,
                deny_status="failed",
                deny_code=exc.code,
                deny_message=str(exc),
            )

    return AuthorizedDataTaskTarget(
        allowed=True,
        run_id=norm_run_id,
        job_key=job_key,
        owner_user_id=owner_user_id,
        owner_platform_user_id=bound_platform_uid,
        platform=platform,
        target_kind=target_kind,
        requested_target=cleaned_target,
        canonical_target_address=canonical_target_address,
        recipient_id=recipient_id,
        plan=resolved_plan,
    )


_RECONCILE_REQUIRED_KEYS: tuple[str, ...] = (
    "reconcile_platform",
    "reconcile_recipient_id",
    "reconcile_canonical_target",
    "reconcile_delivery_keys",
)


@dataclass(frozen=True)
class OuterIdentityEnforcementResult:
    """Checked outcome of enforcing and persisting outer notification delivery identity."""

    ok: bool
    code: str = "ok"
    message: str = ""
    metadata: dict[str, Any] | None = None


def build_reconcile_identity_metadata(
    *,
    platform: str,
    recipient_id: str,
    canonical_target_address: str,
    delivery_keys: list[str],
) -> dict[str, Any]:
    """Build immutable recipient and item-key metadata for outer notification reconciliation."""
    return {
        "reconcile_platform": str(platform).strip().lower(),
        "reconcile_recipient_id": str(recipient_id).strip(),
        "reconcile_canonical_target": str(canonical_target_address).strip(),
        "expected_item_count": len(delivery_keys),
        "reconcile_delivery_keys": list(delivery_keys),
    }


def _inspect_stored_reconcile_identity(
    payload: Any,
    *,
    expected_meta: Mapping[str, Any],
) -> Literal["unstamped", "matches", "mismatch", "malformed"]:
    """Classify stored outer `payload_json` against `expected_meta`."""
    if payload is None:
        return "unstamped"
    if not isinstance(payload, Mapping):
        return "malformed"

    present_reconcile_keys = [k for k in _RECONCILE_REQUIRED_KEYS if k in payload]
    raw_expected_count = payload.get("expected_item_count")

    if not present_reconcile_keys:
        if raw_expected_count is not None:
            if (
                isinstance(raw_expected_count, bool)
                or not isinstance(raw_expected_count, int)
                or raw_expected_count <= 0
            ):
                return "malformed"
            if raw_expected_count != int(expected_meta["expected_item_count"]):
                return "mismatch"
        return "unstamped"

    if len(present_reconcile_keys) != len(_RECONCILE_REQUIRED_KEYS):
        return "malformed"

    raw_platform = payload.get("reconcile_platform")
    raw_recipient = payload.get("reconcile_recipient_id")
    raw_canon = payload.get("reconcile_canonical_target")
    raw_keys = payload.get("reconcile_delivery_keys")

    if not isinstance(raw_platform, str) or not raw_platform.strip():
        return "malformed"
    if not isinstance(raw_recipient, str) or not raw_recipient.strip():
        return "malformed"
    if not isinstance(raw_canon, str) or not raw_canon.strip():
        return "malformed"
    if not isinstance(raw_keys, list) or not raw_keys:
        return "malformed"

    cleaned_keys: list[str] = []
    for k in raw_keys:
        if not isinstance(k, str) or not k.strip():
            return "malformed"
        cleaned_keys.append(k.strip())

    if raw_expected_count is not None:
        if (
            isinstance(raw_expected_count, bool)
            or not isinstance(raw_expected_count, int)
            or raw_expected_count <= 0
            or raw_expected_count != len(cleaned_keys)
        ):
            return "malformed"

    if (
        raw_platform.strip().lower() != str(expected_meta["reconcile_platform"]).strip().lower()
        or raw_recipient.strip() != str(expected_meta["reconcile_recipient_id"]).strip()
        or raw_canon.strip() != str(expected_meta["reconcile_canonical_target"]).strip()
        or len(cleaned_keys) != int(expected_meta["expected_item_count"])
        or cleaned_keys != list(expected_meta["reconcile_delivery_keys"])
    ):
        return "mismatch"

    return "matches"


def _is_candidate_outer_delivery_row(
    row: Mapping[str, Any],
    *,
    platform: str,
    target_kind: str,
    raw_ident: str,
    requested_target: str,
    canonical_target_address: str,
) -> bool:
    """Return True when `row` in `dalton_notify_deliveries` represents the same logical target."""
    row_target = str(row.get("target") or "").strip()
    row_payload = row.get("payload_json")
    if isinstance(row_payload, str):
        try:
            parsed_payload = json.loads(row_payload)
        except ValueError:
            parsed_payload = None
        row_payload = parsed_payload
    if isinstance(row_payload, Mapping) and str(row_payload.get("source") or "") in {
        "automation_report",
        "automation_report_failure_alert",
    }:
        return row_target == requested_target.strip()
    if row_target in (requested_target.strip(), canonical_target_address.strip()):
        return True

    row_payload = row.get("payload_json")
    if isinstance(row_payload, Mapping):
        rec_canon = str(row_payload.get("reconcile_canonical_target") or "").strip()
        if rec_canon and rec_canon == canonical_target_address.strip():
            return True

    parsed_row_target = _parse_requested_notify_target(row_target)
    if parsed_row_target is not None:
        r_plat, r_kind, r_ident = parsed_row_target
        if r_plat == platform and r_kind == target_kind:
            if target_kind == "dm":
                return True
            if r_ident == raw_ident:
                return True

    return False


async def _acquire_outer_identity_xact_lock(
    cur: Any,
    *,
    run_id: str,
    target: str,
) -> None:
    """Acquire deterministic transaction-scoped lock for `(run_id, platform, canonical_target)`."""
    try:
        norm_run_id = normalize_run_uuid(run_id)
    except DataTaskArtifactError:
        return
    parsed = _parse_requested_notify_target(target)
    if parsed is None:
        return
    platform, target_kind, raw_ident = parsed
    canonical_lock_target = (
        f"{platform}:@me" if target_kind == "dm" else f"{platform}:{raw_ident}"
    )
    await cur.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s))",
        (f"dalton_outer_identity:{norm_run_id}:{platform}:{canonical_lock_target}",),
    )


async def _persist_reconcile_identity_on_outer_delivery(
    cur: Any,
    *,
    run_id: str,
    platform: str,
    requested_target: str,
    canonical_target_address: str,
    recipient_id: str,
    delivery_keys: list[str],
    job_key: str = "",
    owner_user_id: str = "",
    target_kind: str = "",
    raw_ident: str = "",
    create_missing: bool = True,
    outer_channel: str = "",
    is_failure_alert: bool = False,
    ops_notify_source: bool = False,
) -> OuterIdentityEnforcementResult:
    """Atomically verify and stamp original recipient and ordered item keys on `dalton_notify_deliveries`."""
    cleaned_recipient = str(recipient_id or "").strip()
    cleaned_canon = str(canonical_target_address or "").strip()
    cleaned_req = str(requested_target or "").strip()
    cleaned_platform = str(platform or "").strip().lower()
    eff_outer_channel = str(outer_channel or "").strip().lower() or cleaned_platform
    if not delivery_keys or not cleaned_recipient or not cleaned_canon or not cleaned_platform:
        return OuterIdentityEnforcementResult(
            ok=False,
            code="invalid_reconcile_metadata",
            message="Recipient identity and ordered delivery keys are required.",
        )

    parsed_req = _parse_requested_notify_target(cleaned_req or cleaned_canon)
    eff_target_kind = target_kind or (parsed_req[1] if parsed_req else ("dm" if cleaned_canon.endswith(":@me") else "group"))
    eff_raw_ident = raw_ident or (parsed_req[2] if parsed_req else "")

    expected_meta = build_reconcile_identity_metadata(
        platform=cleaned_platform,
        recipient_id=cleaned_recipient,
        canonical_target_address=cleaned_canon,
        delivery_keys=delivery_keys,
    )

    await cur.execute(
        "SELECT pg_advisory_xact_lock(hashtext(%s))",
        (f"dalton_outer_identity:{run_id}:{cleaned_platform}:{cleaned_canon}",),
    )

    await cur.execute(
        """
        SELECT delivery_id::text AS delivery_id,
               user_id,
               channel,
               target,
               status,
               payload_json
        FROM dalton_notify_deliveries
        WHERE execution_id = %s
          AND channel = %s
        ORDER BY target ASC, delivery_id ASC
        FOR UPDATE
        """,
        (run_id, eff_outer_channel),
    )
    fetched_rows = await cur.fetchall()
    if not isinstance(fetched_rows, list):
        return OuterIdentityEnforcementResult(ok=True, metadata=expected_meta)

    await cur.execute(
        """
        SELECT delivery_key, user_id
        FROM dalton_channel_deliveries
        WHERE kind = 'data_task'
          AND run_id = %s
          AND platform = %s
          AND target_address = %s
        """,
        (run_id, cleaned_platform, cleaned_canon),
    )
    existing_item_rows = await cur.fetchall()
    if isinstance(existing_item_rows, list):
        allowed_key_set = set(delivery_keys)
        allow_holder_uid_mismatch = bool(ops_notify_source and cleaned_platform == "weixin")
        for ir in existing_item_rows:
            if not isinstance(ir, Mapping):
                continue
            ir_uid = str(ir.get("user_id") or "").strip()
            ir_key = str(ir.get("delivery_key") or "").strip()
            ir_is_alert_key = ":failure_alert:item:" in ir_key
            if ir_is_alert_key != bool(is_failure_alert):
                continue
            if (not allow_holder_uid_mismatch and owner_user_id and ir_uid and ir_uid != owner_user_id) or (
                ir_key and ir_key not in allowed_key_set
            ):
                return OuterIdentityEnforcementResult(
                    ok=False,
                    code="recipient_identity_conflict",
                    message="Existing item delivery records conflict with the current recipient identity.",
                )

    candidate_rows = [
        r
        for r in fetched_rows
        if isinstance(r, Mapping)
        and _is_candidate_outer_delivery_row(
            r,
            platform=cleaned_platform,
            target_kind=eff_target_kind,
            raw_ident=eff_raw_ident,
            requested_target=cleaned_req,
            canonical_target_address=cleaned_canon,
        )
    ]

    if not candidate_rows:
        if not create_missing:
            return OuterIdentityEnforcementResult(
                ok=False,
                code="outer_delivery_missing",
                message="Saved report delivery row is not present for this target.",
            )
        eff_job_key = str(job_key or "").strip()
        eff_owner_uid = str(owner_user_id or "").strip()
        if not eff_owner_uid:
            from src.dalton.access_tiers import get_primary_admin_user_id

            eff_owner_uid = str((await get_primary_admin_user_id()) or "").strip()
        route_key = f"data:{eff_job_key}" if eff_job_key else "data:unknown"
        initial_payload: dict[str, Any] = {
            "route_key": route_key,
            "automation_id": route_key,
            **({"job_key": eff_job_key} if eff_job_key else {}),
            **expected_meta,
        }
        await cur.execute(
            """
            INSERT INTO dalton_notify_deliveries (
                delivery_id, execution_id, automation_id, user_id,
                channel, target, status, attempt_count, payload_json
            )
            VALUES (%s::uuid, %s, %s, %s, %s, %s, 'pending', 0, %s::jsonb)
            ON CONFLICT (execution_id, channel, target) DO NOTHING
            """,
            (
                str(uuid4()),
                run_id,
                route_key,
                eff_owner_uid,
                cleaned_platform,
                cleaned_req or cleaned_canon,
                json.dumps(initial_payload, ensure_ascii=False),
            ),
        )
        await cur.execute(
            """
            SELECT delivery_id::text AS delivery_id,
                   user_id,
                   channel,
                   target,
                   status,
                   payload_json
            FROM dalton_notify_deliveries
            WHERE execution_id = %s
              AND channel = %s
            ORDER BY target ASC, delivery_id ASC
            FOR UPDATE
            """,
            (run_id, cleaned_platform),
        )
        refetched_rows = await cur.fetchall()
        if not isinstance(refetched_rows, list) or type(getattr(cur, "rowcount", None)) is not int:
            return OuterIdentityEnforcementResult(ok=True, metadata=expected_meta)
        candidate_rows = [
            r
            for r in refetched_rows
            if isinstance(r, Mapping)
            and _is_candidate_outer_delivery_row(
                r,
                platform=cleaned_platform,
                target_kind=eff_target_kind,
                raw_ident=eff_raw_ident,
                requested_target=cleaned_req,
                canonical_target_address=cleaned_canon,
            )
        ]
        if not candidate_rows:
            return OuterIdentityEnforcementResult(
                ok=False,
                code="outer_delivery_missing",
                message="Unable to persist or lock outer notification delivery record.",
            )

    unstamped_delivery_ids: list[str] = []
    for crow in candidate_rows:
        crow_uid = str(crow.get("user_id") or "").strip()
        if owner_user_id and crow_uid and crow_uid != owner_user_id:
            return OuterIdentityEnforcementResult(
                ok=False,
                code="recipient_identity_conflict",
                message="Outer notification record belongs to a different user.",
            )
        state = _inspect_stored_reconcile_identity(
            crow.get("payload_json"),
            expected_meta=expected_meta,
        )
        if state == "malformed":
            return OuterIdentityEnforcementResult(
                ok=False,
                code="invalid_reconcile_metadata",
                message="Persisted outer notification identity metadata is partial or malformed.",
            )
        if state == "mismatch":
            return OuterIdentityEnforcementResult(
                ok=False,
                code="recipient_identity_conflict",
                message="Current recipient or delivery plan does not match the persisted identity for this notification.",
            )
        if state == "unstamped":
            did = str(crow.get("delivery_id") or "").strip()
            if not did:
                return OuterIdentityEnforcementResult(
                    ok=False,
                    code="invalid_reconcile_metadata",
                    message="Outer notification record is missing delivery_id.",
                )
            unstamped_delivery_ids.append(did)

    if unstamped_delivery_ids:
        await cur.execute(
            """
            UPDATE dalton_notify_deliveries
            SET payload_json = COALESCE(payload_json, '{}'::jsonb) || %s::jsonb,
                updated_at = NOW()
            WHERE delivery_id = ANY(%s::uuid[])
              AND NOT (
                  COALESCE(payload_json, '{}'::jsonb) ? 'reconcile_platform'
                  OR COALESCE(payload_json, '{}'::jsonb) ? 'reconcile_recipient_id'
                  OR COALESCE(payload_json, '{}'::jsonb) ? 'reconcile_canonical_target'
                  OR COALESCE(payload_json, '{}'::jsonb) ? 'reconcile_delivery_keys'
              )
            RETURNING delivery_id::text AS delivery_id, payload_json
            """,
            (
                json.dumps(expected_meta, ensure_ascii=False),
                unstamped_delivery_ids,
            ),
        )
        updated_rows = await cur.fetchall()
        if not isinstance(updated_rows, list) or len(updated_rows) != len(unstamped_delivery_ids):
            return OuterIdentityEnforcementResult(
                ok=False,
                code="recipient_identity_conflict",
                message="Concurrent outer notification identity update prevented stamping all candidate records.",
            )
        for urow in updated_rows:
            upayload = urow.get("payload_json") if isinstance(urow, Mapping) else None
            if _inspect_stored_reconcile_identity(upayload, expected_meta=expected_meta) != "matches":
                return OuterIdentityEnforcementResult(
                    ok=False,
                    code="invalid_reconcile_metadata",
                    message="Updated outer notification identity metadata failed post-write verification.",
                )

    return OuterIdentityEnforcementResult(ok=True, metadata=expected_meta)


async def _resolve_data_task_monitor_url(
    auth: AuthorizedDataTaskTarget,
) -> str | None:
    """Resolve optional ``monitor_url`` for a data-job bound monitor when allowed."""
    from src.dalton.capabilities import CapabilityId, has_capability
    from src.dalton.monitors import db as monitor_db
    from src.dalton.monitors.data_job_registry import get_registered_monitor_bindings
    from src.dalton.monitors.permissions import (
        can_view_monitor,
        is_monitor_capability_enabled,
    )
    from src.dalton.notify.dispatch import normalize_public_web_base_url
    from src.dalton.settings import get_dalton_public_app_url

    if not (
        has_capability(CapabilityId.CHANNEL_GATEWAY)
        and has_capability(CapabilityId.DATA_JOBS)
    ):
        return None
    bindings = get_registered_monitor_bindings(auth.job_key)
    if not bindings:
        return None
    public_base = normalize_public_web_base_url(get_dalton_public_app_url())
    if not public_base:
        return None
    monitor = await monitor_db.get_monitor_by_data_job(auth.job_key)
    if monitor is None:
        monitor = await monitor_db.get_monitor_by_slug(bindings[0].slug)
    if monitor is None or not is_monitor_capability_enabled(monitor):
        return None
    if auth.target_kind == "group":
        # Group targets may be read by company members; only expose public/company monitors.
        if monitor.visibility not in ("public", "company"):
            return None
    else:
        if not await can_view_monitor(monitor, auth.owner_user_id):
            return None
    return f"{public_base}/monitors/{monitor.slug}"


async def authorize_data_task_notification_plan(
    *,
    run_id: str,
    target: str,
    path_map: DataTaskPathMap | None = None,
    conn: Any = None,
    delivery_source: str | None = None,
    resolve_enabled_fn: Callable[[str | None], Awaitable[bool]] | None = None,
    resolve_overrides_fn: Callable[[str | None], Awaitable[dict[str, bool]]] | None = None,
    resolve_targets_fn: Callable[[str | None], Awaitable[list[str]]] | None = None,
    resolve_routes_fn: Callable[[str | None], Awaitable[dict[str, list[str]]]] | None = None,
    is_admin_fn: Callable[[str | None], Awaitable[bool]] | None = None,
) -> dict[str, Any]:
    """Authorize ``(run_id, target)`` and return the validated, redacted delivery plan."""
    async with get_db_connection(conn) as owned_conn:
        async with owned_conn.transaction():
            async with owned_conn.cursor(row_factory=dict_row) as cur:
                await _lock_saved_report_before_outer_identity(cur, run_id)
                await _acquire_outer_identity_xact_lock(cur, run_id=run_id, target=target)
                auth = await _authorize_run_and_target_in_tx(
                    cur,
                    owned_conn,
                    run_id=run_id,
                    target=target,
                    path_map=path_map,
                    require_plan=True,
                    delivery_source=delivery_source,
                    resolve_enabled_fn=resolve_enabled_fn,
                    resolve_overrides_fn=resolve_overrides_fn,
                    resolve_targets_fn=resolve_targets_fn,
                    resolve_routes_fn=resolve_routes_fn,
                    is_admin_fn=is_admin_fn,
                )
                if not auth.allowed or auth.plan is None:
                    return {
                        "authorized": False,
                        "status": auth.deny_status,
                        "code": auth.deny_code,
                        "message": auth.deny_message,
                    }

                key_scope = (
                    "failure_alert"
                    if (auth.is_failure_alert and auth.outer_channel.endswith(":failure_alert"))
                    else None
                )
                delivery_keys = [
                    build_data_task_item_delivery_key(
                        run_id=auth.run_id,
                        platform=auth.platform,
                        recipient_id=auth.recipient_id,
                        item_index=item.item_index,
                        key_scope=key_scope,
                    )
                    for item in auth.plan.items
                ]
                identity_outcome = await _persist_reconcile_identity_on_outer_delivery(
                    cur,
                    run_id=auth.run_id,
                    job_key=auth.job_key,
                    owner_user_id=auth.owner_user_id,
                    platform=auth.platform,
                    target_kind=auth.target_kind,
                    requested_target=auth.requested_target,
                    canonical_target_address=auth.canonical_target_address,
                    recipient_id=auth.recipient_id,
                    delivery_keys=delivery_keys,
                    create_missing=auth.create_outer_row,
                    outer_channel=auth.outer_channel or auth.platform,
                    is_failure_alert=bool(key_scope == "failure_alert"),
                    ops_notify_source=auth.ops_notify_source,
                )
                if not identity_outcome.ok:
                    return {
                        "authorized": False,
                        "status": "failed",
                        "code": identity_outcome.code,
                        "message": identity_outcome.message,
                    }
                existing_by_key: dict[str, dict[str, Any]] = {}
                if delivery_keys:
                    await cur.execute(
                        """
                        SELECT delivery_key, status, sent_chunks, total_chunks, error_code
                        FROM dalton_channel_deliveries
                        WHERE delivery_key = ANY(%s)
                        """,
                        (delivery_keys,),
                    )
                    for row in await cur.fetchall():
                        existing_by_key[str(row["delivery_key"])] = dict(row)

                wire_items: list[dict[str, Any]] = []
                for item, d_key in zip(auth.plan.items, delivery_keys, strict=True):
                    item_dict = item.to_wire_dict(delivery_key=d_key)
                    ex = existing_by_key.get(d_key)
                    item_dict["existing_status"] = str(ex["status"]) if ex else None
                    wire_items.append(item_dict)

                plan_payload: dict[str, Any] = {
                    "authorized": True,
                    "status": "authorized",
                    "run_id": auth.run_id,
                    "job_key": auth.job_key,
                    "owner_user_id": auth.owner_user_id,
                    "platform": auth.platform,
                    "target_kind": auth.target_kind,
                    "requested_target": auth.requested_target,
                    "canonical_target_address": auth.canonical_target_address,
                    "recipient_id": auth.recipient_id,
                    "items": wire_items,
                    "thread_id": auth.thread_id,
                    "workspace_id": auth.workspace_id,
                }
                if auth.owner_platform_user_id is not None:
                    plan_payload["owner_platform_user_id"] = auth.owner_platform_user_id
                monitor_url = await _resolve_data_task_monitor_url(auth)
                if monitor_url:
                    plan_payload["monitor_url"] = monitor_url
                return plan_payload


async def authorize_and_claim_data_task_delivery(
    *,
    delivery_key: str,
    run_id: str | None = None,
    target: str | None = None,
    has_non_empty_text: bool = True,
    total_chunks: int = 0,
    gateway_epoch: int | None = None,
    require_gateway_epoch: bool = False,
    path_map: DataTaskPathMap | None = None,
    conn: Any = None,
    resolve_enabled_fn: Callable[[str | None], Awaitable[bool]] | None = None,
    resolve_overrides_fn: Callable[[str | None], Awaitable[dict[str, bool]]] | None = None,
    resolve_targets_fn: Callable[[str | None], Awaitable[list[str]]] | None = None,
    resolve_routes_fn: Callable[[str | None], Awaitable[dict[str, list[str]]]] | None = None,
    is_admin_fn: Callable[[str | None], Awaitable[bool]] | None = None,
) -> dict[str, Any]:
    """I-6 ``kind='data_task'`` path: serialize, check idempotency, re-authorize, and claim ``in_flight``."""
    from src.dalton.capabilities import require_channel_platform_capability
    from src.dalton.database import weixin_multi_account as wx_db

    cleaned_key = str(delivery_key or "").strip()
    cleaned_rid = str(run_id or "").strip()
    cleaned_target = str(target or "").strip()
    if not cleaned_key or not cleaned_rid or not cleaned_target:
        return {
            "claim_status": "denied",
            "status": "failed",
            "code": "not_allowed",
            "message": "delivery_key, run_id, and target are required for data_task delivery.",
        }

    async with get_db_connection(conn) as owned_conn:
        async with owned_conn.transaction():
            async with owned_conn.cursor(row_factory=dict_row) as cur:
                if gateway_epoch is not None or require_gateway_epoch:
                    req_plat_hint = (
                        cleaned_target.split(":", 1)[0].strip().lower()
                        if ":" in cleaned_target
                        else None
                    )
                    await wx_db.verify_gateway_epoch_in_tx(
                        cur,
                        gateway_epoch,
                        required=require_gateway_epoch,
                        platform=req_plat_hint,
                        enforce_post_lease_for_non_weixin=False,
                    )
                await _lock_saved_report_before_outer_identity(cur, cleaned_rid)
                await _acquire_outer_identity_xact_lock(
                    cur,
                    run_id=cleaned_rid,
                    target=cleaned_target,
                )
                await cur.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    (f"dalton_delivery:{cleaned_key}",),
                )
                # R11 (Codex #2 / Grok high): Align failed re-claim lock order with
                # unbind_weixin_account (weixin_accounts FOR KEY SHARE -> deliveries FOR UPDATE)
                # to prevent AB-BA deadlocks when re-claiming a failed Weixin delivery.
                await cur.execute(
                    """
                    SELECT user_id, platform,
                           weixin_account_id::text AS weixin_account_id
                    FROM dalton_channel_deliveries
                    WHERE delivery_key = %s
                    """,
                    (cleaned_key,),
                )
                pre_del = await cur.fetchone()
                existing = None
                if pre_del is not None:
                    if str(pre_del.get("platform") or "").strip().lower() == "weixin":
                        await _lock_weixin_account_for_key_share_in_tx(
                            cur,
                            user_id=pre_del.get("user_id"),
                            account_id=pre_del.get("weixin_account_id"),
                        )
                    await cur.execute(
                        """
                        SELECT * FROM dalton_channel_deliveries
                        WHERE delivery_key = %s
                        FOR UPDATE
                        """,
                        (cleaned_key,),
                    )
                    existing = await cur.fetchone()
                if existing:
                    if str(existing.get("platform") or "").strip().lower() == "weixin" and (
                        gateway_epoch is not None or require_gateway_epoch
                    ):
                        await wx_db.verify_gateway_epoch_in_tx(
                            cur,
                            gateway_epoch,
                            required=require_gateway_epoch,
                            platform="weixin",
                        )
                    ex_status = str(existing["status"])
                    if ex_status in ("sent", "partial"):
                        return {
                            "claim_status": "already_completed",
                            "status": ex_status,
                            "first_response_json": existing.get("first_response_json"),
                            "platform": existing["platform"],
                            "target_address": existing["target_address"],
                            "is_current": False,
                        }
                    if ex_status in ("in_flight", "unknown"):
                        return {
                            "claim_status": "in_flight_or_unknown",
                            "status": "unknown",
                            "code": "in_flight",
                            "message": "An earlier attempt of this data-task item is in flight or uncertain.",
                            "platform": existing["platform"],
                            "target_address": existing["target_address"],
                            "is_current": False,
                        }

                claim_delivery_source = (
                    "automation_report_failure_alert"
                    if ":failure_alert:item:" in cleaned_key
                    else None
                )
                auth = await _authorize_run_and_target_in_tx(
                    cur,
                    owned_conn,
                    run_id=cleaned_rid,
                    target=cleaned_target,
                    path_map=path_map,
                    require_plan=True,
                    delivery_source=claim_delivery_source,
                    resolve_enabled_fn=resolve_enabled_fn,
                    resolve_overrides_fn=resolve_overrides_fn,
                    resolve_targets_fn=resolve_targets_fn,
                    resolve_routes_fn=resolve_routes_fn,
                    is_admin_fn=is_admin_fn,
                )
                if not auth.allowed or auth.plan is None:
                    return {
                        "claim_status": "denied",
                        "status": auth.deny_status if auth.deny_status in ("failed", "unknown") else "failed",
                        "code": auth.deny_code,
                        "message": auth.deny_message,
                    }

                key_scope = (
                    "failure_alert"
                    if (auth.is_failure_alert and auth.outer_channel.endswith(":failure_alert"))
                    else None
                )
                ordered_expected_keys = [
                    build_data_task_item_delivery_key(
                        run_id=auth.run_id,
                        platform=auth.platform,
                        recipient_id=auth.recipient_id,
                        item_index=item.item_index,
                        key_scope=key_scope,
                    )
                    for item in auth.plan.items
                ]
                expected_keys = set(ordered_expected_keys)
                if cleaned_key not in expected_keys:
                    return {
                        "claim_status": "denied",
                        "status": "failed",
                        "code": "not_allowed",
                        "message": "delivery_key does not match an authorized item for this run and target.",
                    }

                identity_outcome = await _persist_reconcile_identity_on_outer_delivery(
                    cur,
                    run_id=auth.run_id,
                    job_key=auth.job_key,
                    owner_user_id=auth.owner_user_id,
                    platform=auth.platform,
                    target_kind=auth.target_kind,
                    requested_target=auth.requested_target,
                    canonical_target_address=auth.canonical_target_address,
                    recipient_id=auth.recipient_id,
                    delivery_keys=ordered_expected_keys,
                    create_missing=auth.create_outer_row,
                    outer_channel=auth.outer_channel or auth.platform,
                    is_failure_alert=bool(key_scope == "failure_alert"),
                    ops_notify_source=auth.ops_notify_source,
                )
                if not identity_outcome.ok:
                    return {
                        "claim_status": "denied",
                        "status": "failed",
                        "code": identity_outcome.code,
                        "message": identity_outcome.message,
                    }

                require_channel_platform_capability(auth.platform)
                wx_account_id: str | None = None
                wx_bot_id: str | None = None
                wx_bot_gen: int | None = None
                wx_recipient_id: str | None = None
                wx_ctx_token: str | None = None
                wx_ctx_version: int | None = None
                wx_delivery_user_id: str = auth.owner_user_id
                if auth.platform == "weixin":
                    if gateway_epoch is not None or require_gateway_epoch:
                        await wx_db.verify_gateway_epoch_in_tx(
                            cur,
                            gateway_epoch,
                            required=require_gateway_epoch,
                            platform="weixin",
                        )
                    from src.dalton.access_tiers import (
                        check_team_member_status_live,
                        evaluate_weixin_member_access,
                        get_user_tier,
                    )
                    from src.server.database.encryption import get_encryption_key

                    if auth.ops_notify_source:
                        await cur.execute(
                            """
                            SELECT account_id::text AS account_id, user_id, ilink_bot_id,
                                   bot_generation, ilink_user_id, status
                            FROM dalton_channel_weixin_accounts
                            WHERE status = 'active'
                              AND ilink_user_id = %s
                            ORDER BY updated_at DESC, account_id ASC
                            FOR KEY SHARE
                            """,
                            (str(auth.recipient_id),),
                        )
                        wx_acc = await cur.fetchone()
                        if not wx_acc:
                            return {
                                "claim_status": "denied",
                                "status": "failed",
                                "code": "not_linked",
                                "message": "No active Weixin account matches this global ops notify target.",
                            }
                        wx_holder_uid = str(wx_acc.get("user_id") or "").strip()
                        await cur.execute(
                            "SELECT enabled, allow_external FROM dalton_channel_weixin_config WHERE singleton_id = 1"
                        )
                        cfg_row = await cur.fetchone()
                        if wx_holder_uid:
                            wx_delivery_user_id = wx_holder_uid
                            roster = await check_team_member_status_live(
                                wx_holder_uid, conn=owned_conn
                            )
                            if roster == "lookup_error":
                                from fastapi import HTTPException

                                raise HTTPException(
                                    status_code=503,
                                    detail={
                                        "code": "roster_lookup_error",
                                        "retryable": True,
                                        "message": "Unable to verify team membership right now.",
                                    },
                                )
                            if roster != "active":
                                return {
                                    "claim_status": "denied",
                                    "status": "failed",
                                    "code": "member_not_in_roster",
                                    "message": "Weixin account holder is no longer in the team roster.",
                                }
                            holder_tier = await get_user_tier(wx_holder_uid)
                            acc_ok, acc_deny = evaluate_weixin_member_access(
                                holder_tier,
                                channel_enabled=bool(cfg_row["enabled"]) if cfg_row else True,
                                db_allow_external=cfg_row["allow_external"] if cfg_row else None,
                            )
                            if not acc_ok:
                                return {
                                    "claim_status": "denied",
                                    "status": "failed",
                                    "code": acc_deny or "weixin_channel_disabled",
                                    "message": "Weixin channel is disabled for this member.",
                                }
                        elif cfg_row is not None and not bool(cfg_row["enabled"]):
                            return {
                                "claim_status": "denied",
                                "status": "failed",
                                "code": "weixin_channel_disabled",
                                "message": "Weixin channel is disabled.",
                            }
                    else:
                        roster = await check_team_member_status_live(
                            auth.owner_user_id, conn=owned_conn
                        )
                        if roster == "lookup_error":
                            from fastapi import HTTPException

                            raise HTTPException(
                                status_code=503,
                                detail={
                                    "code": "roster_lookup_error",
                                    "retryable": True,
                                    "message": "Unable to verify team membership right now.",
                                },
                            )
                        if roster != "active":
                            return {
                                "claim_status": "denied",
                                "status": "failed",
                                "code": "member_not_in_roster",
                                "message": "Owner is no longer in the team roster.",
                            }
                        await cur.execute(
                            "SELECT enabled, allow_external FROM dalton_channel_weixin_config WHERE singleton_id = 1"
                        )
                        cfg_row = await cur.fetchone()
                        user_tier = await get_user_tier(auth.owner_user_id)
                        acc_ok, acc_deny = evaluate_weixin_member_access(
                            user_tier,
                            channel_enabled=bool(cfg_row["enabled"]) if cfg_row else True,
                            db_allow_external=cfg_row["allow_external"] if cfg_row else None,
                        )
                        if not acc_ok:
                            return {
                                "claim_status": "denied",
                                "status": "failed",
                                "code": acc_deny or "weixin_channel_disabled",
                                "message": "Weixin channel is disabled for this member.",
                            }
                        await cur.execute(
                            """
                            SELECT account_id::text AS account_id, ilink_bot_id,
                                   bot_generation, ilink_user_id, status
                            FROM dalton_channel_weixin_accounts
                            WHERE user_id = %s AND status = 'active'
                            FOR KEY SHARE
                            """,
                            (auth.owner_user_id,),
                        )
                        wx_acc = await cur.fetchone()
                        if (
                            not wx_acc
                            or str(wx_acc.get("ilink_user_id") or "").strip()
                            != str(auth.recipient_id)
                        ):
                            return {
                                "claim_status": "denied",
                                "status": "failed",
                                "code": "not_linked",
                                "message": "Owner has no matching active Weixin account.",
                            }
                    wx_account_id = str(wx_acc["account_id"])
                    wx_bot_id = str(wx_acc["ilink_bot_id"])
                    wx_bot_gen = int(wx_acc["bot_generation"])
                    wx_recipient_id = str(auth.recipient_id)
                    enc_key = get_encryption_key()
                    wx_ctx_token, wx_ctx_version, is_stale = (
                        await wx_db.resolve_weixin_account_context_token_in_tx(
                            cur,
                            enc_key=enc_key,
                            account_id=wx_account_id,
                            bot_generation=wx_bot_gen,
                            platform_user_id=wx_recipient_id,
                        )
                    )
                    if is_stale:
                        return {
                            "claim_status": "denied",
                            "status": "failed",
                            "code": "weixin_context_token_stale",
                            "message": "Weixin reply token expired; send any message to your bot first.",
                        }
                    if not wx_ctx_token:
                        return {
                            "claim_status": "denied",
                            "status": "failed",
                            "code": "weixin_context_token_missing",
                            "message": "Weixin reply token is not activated yet; send any message to your bot first.",
                        }

                if auth.platform == "weixin":
                    await cur.execute(
                        """
                        INSERT INTO dalton_channel_deliveries (
                            delivery_key, kind, user_id, thread_id, run_id, execution_id,
                            is_current, has_non_empty_text, platform, target_address,
                            status, total_chunks, sent_chunks, platform_message_ids,
                            files_status,
                            weixin_account_id, weixin_bot_id, weixin_bot_generation, weixin_recipient_id,
                            created_at, updated_at
                        )
                        VALUES (%s, 'data_task', %s, NULL, %s, %s::uuid, FALSE, %s, %s, %s, 'in_flight', %s, 0, '[]'::jsonb, '[]'::jsonb, %s::uuid, %s, %s, %s, NOW(), NOW())
                        ON CONFLICT (delivery_key) DO UPDATE SET
                            user_id = EXCLUDED.user_id,
                            status = 'in_flight',
                            total_chunks = EXCLUDED.total_chunks,
                            weixin_account_id = EXCLUDED.weixin_account_id,
                            weixin_bot_id = EXCLUDED.weixin_bot_id,
                            weixin_bot_generation = EXCLUDED.weixin_bot_generation,
                            weixin_recipient_id = EXCLUDED.weixin_recipient_id,
                            error_code = NULL,
                            error_message = NULL,
                            updated_at = NOW()
                        """,
                        (
                            cleaned_key,
                            wx_delivery_user_id,
                            auth.run_id,
                            auth.run_id,
                            bool(has_non_empty_text),
                            auth.platform,
                            auth.canonical_target_address,
                            int(total_chunks or 0),
                            wx_account_id,
                            wx_bot_id,
                            wx_bot_gen,
                            wx_recipient_id,
                        ),
                    )
                else:
                    await cur.execute(
                        """
                        INSERT INTO dalton_channel_deliveries (
                            delivery_key, kind, user_id, thread_id, run_id, execution_id,
                            is_current, has_non_empty_text, platform, target_address,
                            status, total_chunks, sent_chunks, platform_message_ids,
                            files_status, created_at, updated_at
                        )
                        VALUES (%s, 'data_task', %s, NULL, %s, %s::uuid, FALSE, %s, %s, %s, 'in_flight', %s, 0, '[]'::jsonb, '[]'::jsonb, NOW(), NOW())
                        ON CONFLICT (delivery_key) DO UPDATE SET
                            status = 'in_flight',
                            total_chunks = EXCLUDED.total_chunks,
                            error_code = NULL,
                            error_message = NULL,
                            updated_at = NOW()
                        """,
                        (
                            cleaned_key,
                            auth.owner_user_id,
                            auth.run_id,
                            auth.run_id,
                            bool(has_non_empty_text),
                            auth.platform,
                            auth.canonical_target_address,
                            int(total_chunks or 0),
                        ),
                    )

                claim_res: dict[str, Any] = {
                    "claim_status": "claimed",
                    "recipient_id": auth.recipient_id,
                    "platform": auth.platform,
                    "target_address": auth.canonical_target_address,
                    "is_current": False,
                    "home_workspace_id": get_home_workspace_id(auth.owner_user_id),
                    "weixin_context_token": wx_ctx_token,
                }
                if auth.platform == "weixin":
                    claim_res["weixin_account_id"] = wx_account_id
                    claim_res["weixin_bot_id"] = wx_bot_id
                    claim_res["weixin_bot_generation"] = wx_bot_gen
                    claim_res["weixin_context_token_version"] = wx_ctx_version
                return claim_res


async def load_authorized_data_task_artifact(
    *,
    run_id: str,
    artifact_id: str,
    path_map: DataTaskPathMap | None = None,
    conn: Any = None,
) -> ValidatedArtifactBytes:
    """Verify ``run_id`` is an eligible succeeded production run and read ``artifact_id`` safely."""
    norm_run_id = normalize_run_uuid(run_id)
    paths = path_map or build_path_map()

    async with get_db_connection(conn) as owned_conn:
        async with owned_conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                """
                SELECT r.run_id::text AS run_id,
                       r.job_key,
                       r.status,
                       r.notify_status,
                       r.outbox_payload,
                       r.log_tail,
                       d.job_key AS def_job_key,
                       d.enabled AS task_enabled,
                       d.notify_enabled AS task_notify_enabled
                FROM dalton_data_task_runs r
                LEFT JOIN dalton_data_task_defs d
                  ON d.job_key = r.job_key
                WHERE r.run_id = %s::uuid
                """,
                (norm_run_id,),
            )
            run_row = await cur.fetchone()

    if not run_row or not run_row.get("def_job_key"):
        raise DataTaskArtifactNotFoundError("Data-task run not found")

    if str(run_row.get("status") or "").strip().lower() != "succeeded":
        raise DataTaskArtifactError("Data-task run did not succeed", code="run_not_succeeded")

    notify_status = str(run_row.get("notify_status") or "").strip().lower()
    if notify_status == "preview_only" or notify_status not in ("pending_dispatch", "dispatched"):
        raise DataTaskArtifactError(
            "Preview/trial run artifacts cannot be fetched for live channel delivery",
            code="preview_run_forbidden",
        )

    if not bool(run_row.get("task_enabled")) or not bool(run_row.get("task_notify_enabled")):
        raise DataTaskArtifactError("Data-task notifications are disabled", code="task_disabled")

    job_key = str(run_row["job_key"]).strip()
    raw_outbox = _load_persisted_run_raw_outbox(
        norm_run_id,
        job_key,
        db_outbox_payload=run_row.get("outbox_payload"),
        log_tail=run_row.get("log_tail"),
        path_map=paths,
    )
    run_art_dir = paths.backend_run_artifacts_dir(norm_run_id)
    plan = build_data_task_delivery_plan(
        run_id=norm_run_id,
        job_key=job_key,
        raw_outbox=raw_outbox,
        run_artifacts_dir=run_art_dir,
    )
    try:
        return read_validated_run_artifact(
            run_id=norm_run_id,
            artifact_id=artifact_id,
            plan=plan,
            run_artifacts_dir=run_art_dir,
        )
    except DataTaskArtifactNotFoundError:
        if job_key != "us-etf-monthly-flows":
            raise
        mirror_target = etf_discord_mirror_plan_target(raw_outbox, run_art_dir)
        if mirror_target is None:
            raise
        mirror_plan = build_data_task_delivery_plan(
            run_id=norm_run_id,
            job_key=job_key,
            raw_outbox=raw_outbox,
            run_artifacts_dir=run_art_dir,
            delivery_platform="discord",
            delivery_target=mirror_target,
        )
        return read_validated_run_artifact(
            run_id=norm_run_id,
            artifact_id=artifact_id,
            plan=mirror_plan,
            run_artifacts_dir=run_art_dir,
        )


def _derive_expected_item_count_from_persisted_payload(
    payload: Mapping[str, Any] | None,
) -> int | None:
    """Derive expected item count `N` (`0 .. N-1`) strictly from frozen outer `payload_json`."""
    if not isinstance(payload, Mapping) or not payload:
        return None

    raw_cards = payload.get("feishu_cards")
    if raw_cards is not None:
        if not isinstance(raw_cards, list) or not raw_cards:
            return None
        if not all(
            isinstance(entry, Mapping) and isinstance(entry.get("card"), Mapping)
            for entry in raw_cards
        ):
            return None
        return len(raw_cards)

    raw_items = payload.get("items")
    if raw_items is not None:
        if not isinstance(raw_items, list) or not raw_items:
            return None
        seen_indices: set[int] = set()
        for pos, raw_item in enumerate(raw_items):
            if not isinstance(raw_item, Mapping):
                return None
            try:
                idx_val = int(raw_item.get("index", pos))
            except (TypeError, ValueError):
                return None
            if idx_val < 0 or idx_val in seen_indices:
                return None
            seen_indices.add(idx_val)
        if sorted(seen_indices) != list(range(len(raw_items))):
            return None
        return len(raw_items)

    explicit_count = payload.get("expected_item_count")
    if isinstance(explicit_count, int) and not isinstance(explicit_count, bool) and explicit_count > 0:
        return explicit_count

    if isinstance(payload.get("card"), Mapping):
        return 1

    for text_key in ("feishu_message", "message", "text", "summary"):
        val = payload.get(text_key)
        if isinstance(val, str) and val.strip():
            return 1

    return None


async def ensure_outer_reconcile_identity_persisted(
    *,
    run_id: str,
    channel: str,
    target: str,
    owner_user_id: str,
    payload: Mapping[str, Any] | None = None,
    conn: Any = None,
) -> dict[str, Any] | None:
    """Resolve and persist immutable recipient/item-key identity on the outer notification before external send."""
    try:
        norm_run_id = normalize_run_uuid(run_id)
    except DataTaskArtifactError:
        return None

    parsed_target = _parse_requested_notify_target(target)
    if parsed_target is None:
        return None
    platform, target_kind, raw_ident = parsed_target
    if platform != str(channel or "").strip().lower():
        return None

    expected_count = _derive_expected_item_count_from_persisted_payload(payload)
    if expected_count is None or expected_count <= 0:
        return None

    try:
        async with get_db_connection(conn) as owned_conn:
            async with owned_conn.transaction():
                async with owned_conn.cursor(row_factory=dict_row) as cur:
                    await _acquire_outer_identity_xact_lock(
                        cur,
                        run_id=norm_run_id,
                        target=target,
                    )
                    if target_kind == "group":
                        canonical_target_address = f"{platform}:{raw_ident}"
                        recipient_id = raw_ident
                    else:
                        canonical_target_address = f"{platform}:@me"
                        if platform == "weixin":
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
                        bound_uid = (
                            str(id_row.get("platform_user_id") or "").strip()
                            if id_row
                            else ""
                        )
                        if platform == "discord":
                            if raw_ident == "@me":
                                if not bound_uid:
                                    return None
                                recipient_id = bound_uid
                            else:
                                if bound_uid and bound_uid != raw_ident:
                                    return {
                                        "conflict": True,
                                        "code": "recipient_identity_conflict",
                                        "message": "Discord identity binding does not match the target recipient.",
                                    }
                                recipient_id = raw_ident
                        else:
                            if raw_ident == "@me":
                                if not bound_uid:
                                    return None
                                recipient_id = bound_uid
                            elif bound_uid:
                                recipient_id = bound_uid
                            else:
                                recipient_id = raw_ident

                    delivery_keys = [
                        build_data_task_item_delivery_key(
                            run_id=norm_run_id,
                            platform=platform,
                            recipient_id=recipient_id,
                            item_index=idx,
                        )
                        for idx in range(expected_count)
                    ]
                    payload_job_key = (
                        str(payload.get("job_key") or "").strip()
                        if isinstance(payload, Mapping)
                        else ""
                    )
                    identity_outcome = await _persist_reconcile_identity_on_outer_delivery(
                        cur,
                        run_id=norm_run_id,
                        job_key=payload_job_key,
                        owner_user_id=owner_user_id,
                        platform=platform,
                        target_kind=target_kind,
                        requested_target=target,
                        canonical_target_address=canonical_target_address,
                        recipient_id=recipient_id,
                        delivery_keys=delivery_keys,
                    )
                    if not identity_outcome.ok:
                        return {
                            "conflict": True,
                            "code": identity_outcome.code,
                            "message": identity_outcome.message,
                        }
                    return dict(identity_outcome.metadata or {})
    except Exception:
        logger.debug(
            "Unable to persist initial reconcile identity for run_id=%s target=%s",
            run_id,
            target,
            exc_info=True,
        )
        return None


async def _resolve_reconcile_recipient_identity(
    cur: Any,
    *,
    norm_run_id: str,
    owner_user_id: str,
    platform: str,
    target_kind: str,
    raw_ident: str,
    expected_count: int,
    payload: Mapping[str, Any] | None = None,
    key_scope: str | None = None,
) -> tuple[str, str, list[str]] | None:
    """Resolve immutable `(canonical_target_address, recipient_id, expected_keys)` without querying current bindings.

    Never consults `dalton_channel_identities` or current routes/preferences.
    1. Uses the persisted `reconcile_*` identity recorded on the outer `dalton_notify_deliveries.payload_json`
       before the first external effect.
    2. For group targets, uses the deterministic group target `(f"{platform}:{raw_ident}", raw_ident)`.
    3. For legacy DM rows lacking `reconcile_*` in `payload_json`, inspects `dalton_channel_deliveries`
       for `(kind='data_task', run_id=norm_run_id, user_id=owner_user_id, platform=platform)` and
       accepts only a single unambiguous recipient matching the legacy target, refusing to guess
       when zero or multiple recipients exist.
    """
    if isinstance(payload, Mapping):
        persisted_platform = str(payload.get("reconcile_platform") or "").strip().lower()
        persisted_recipient = str(payload.get("reconcile_recipient_id") or "").strip()
        persisted_canon = str(payload.get("reconcile_canonical_target") or "").strip()
        persisted_keys = payload.get("reconcile_delivery_keys")

        if persisted_platform and persisted_platform != platform:
            return None

        if persisted_recipient or persisted_keys is not None:
            if not persisted_recipient:
                return None
            if target_kind == "group":
                expected_canon = f"{platform}:{raw_ident}"
                if persisted_recipient != raw_ident:
                    return None
                if persisted_canon and persisted_canon != expected_canon:
                    return None
                canonical_target_address = expected_canon
            else:
                expected_canon = f"{platform}:@me"
                legacy_dm_canon = f"{platform}:user:{persisted_recipient}"
                if persisted_canon and persisted_canon not in (expected_canon, legacy_dm_canon):
                    return None
                canonical_target_address = expected_canon

            computed_keys = [
                build_data_task_item_delivery_key(
                    run_id=norm_run_id,
                    platform=platform,
                    recipient_id=persisted_recipient,
                    item_index=idx,
                    key_scope=key_scope,
                )
                for idx in range(expected_count)
            ]
            if persisted_keys is not None:
                if not isinstance(persisted_keys, list) or len(persisted_keys) != expected_count:
                    return None
                cleaned_persisted_keys = [str(k or "").strip() for k in persisted_keys]
                if cleaned_persisted_keys != computed_keys:
                    return None
            return canonical_target_address, persisted_recipient, computed_keys

    if target_kind == "group":
        canonical_target_address = f"{platform}:{raw_ident}"
        recipient_id = raw_ident
        computed_keys = [
            build_data_task_item_delivery_key(
                run_id=norm_run_id,
                platform=platform,
                recipient_id=recipient_id,
                item_index=idx,
                key_scope=key_scope,
            )
            for idx in range(expected_count)
        ]
        return canonical_target_address, recipient_id, computed_keys

    # Legacy DM row without persisted `reconcile_*` metadata in `payload_json`:
    # Derive strictly from persisted `dalton_channel_deliveries` rows for this run/owner/platform,
    # never from current `dalton_channel_identities`, and refuse if zero or multiple recipients exist.
    canonical_target_address = f"{platform}:@me"
    await cur.execute(
        """
        SELECT delivery_key, target_address
        FROM dalton_channel_deliveries
        WHERE kind = 'data_task'
          AND run_id = %s
          AND user_id = %s
          AND platform = %s
        """,
        (norm_run_id, owner_user_id, platform),
    )
    ledger_rows = await cur.fetchall()
    if not ledger_rows:
        return None

    key_prefix = f"data_task:{norm_run_id}:{platform}:"
    distinct_recipients: set[str] = set()
    for lrow in ledger_rows:
        row_taddr = str(lrow.get("target_address") or "").strip()
        if row_taddr != canonical_target_address:
            continue
        dkey = str(lrow.get("delivery_key") or "").strip()
        if not dkey.startswith(key_prefix):
            return None
        remainder = dkey[len(key_prefix) :]
        if ":item:" not in remainder:
            return None
        rec_part, idx_part = remainder.rsplit(":item:", 1)
        rec_clean = rec_part.strip()
        if not rec_clean or ":" in rec_clean:
            return None
        try:
            idx_int = int(idx_part)
        except (TypeError, ValueError):
            return None
        if idx_int < 0 or idx_int >= expected_count:
            return None
        distinct_recipients.add(rec_clean)

    if len(distinct_recipients) != 1:
        return None

    ledger_recipient = next(iter(distinct_recipients))
    if raw_ident != "@me" and ledger_recipient != raw_ident:
        return None

    computed_keys = [
        build_data_task_item_delivery_key(
            run_id=norm_run_id,
            platform=platform,
            recipient_id=ledger_recipient,
            item_index=idx,
        )
        for idx in range(expected_count)
    ]
    return canonical_target_address, ledger_recipient, computed_keys


async def reconcile_single_data_task_delivery_row(
    row: Mapping[str, Any],
    *,
    uncertain_codes: Sequence[str] | None = None,
    mark_delivery_fn: Callable[..., Awaitable[Any]] | None = None,
    conn: Any = None,
    allow_retry_candidate_statuses: bool = False,
) -> bool:
    """Reconcile a single outer `dalton_notify_deliveries` row against `dalton_channel_deliveries`.

    Read-only unless all expected items for the original persisted recipient identity are
    durably `sent` in `dalton_channel_deliveries`, in which case it atomically transitions
    the outer row to `status = 'sent', error_code = NULL`. A data-task payload then
    converges that run's `notify_status` to `'dispatched'`. A saved automation report
    does not update `dalton_data_task_runs`.
    """
    raw_exec_id = str(row.get("execution_id") or "").strip()
    owner_user_id = str(row.get("user_id") or "").strip()
    channel = str(row.get("channel") or "").strip().lower()
    target = str(row.get("target") or "").strip()
    raw_row_status = str(row.get("status") or "").strip().lower()
    payload = (
        row.get("payload_json")
        if isinstance(row.get("payload_json"), Mapping)
        else None
    )
    if not (raw_exec_id and owner_user_id and channel and target):
        return False

    try:
        norm_run_id = normalize_run_uuid(raw_exec_id)
    except DataTaskArtifactError:
        return False

    parsed_target = _parse_requested_notify_target(target)
    if parsed_target is None:
        return False
    platform, target_kind, raw_ident = parsed_target
    is_failure_alert_channel = channel.endswith(":failure_alert")
    base_channel = channel.split(":", 1)[0] if is_failure_alert_channel else channel
    if platform != base_channel:
        return False

    expected_count = _derive_expected_item_count_from_persisted_payload(payload)
    if expected_count is None or expected_count <= 0:
        return False

    key_scope = "failure_alert" if is_failure_alert_channel else None
    is_ops_weixin = (
        platform == "weixin"
        and isinstance(payload, Mapping)
        and str(payload.get("failure_targets_source") or "").strip() == "ops_settings"
    )

    eff_uncertain_codes = (
        list(uncertain_codes)
        if uncertain_codes is not None
        else sorted(UNCERTAIN_NOTIFY_ERROR_CODES)
    )

    try:
        async with get_db_connection(conn) as row_conn:
            async with row_conn.transaction():
                async with row_conn.cursor(row_factory=dict_row) as cur:
                    resolved_ident = await _resolve_reconcile_recipient_identity(
                        cur,
                        norm_run_id=norm_run_id,
                        owner_user_id=owner_user_id,
                        platform=platform,
                        target_kind=target_kind,
                        raw_ident=raw_ident,
                        expected_count=expected_count,
                        payload=payload,
                        key_scope=key_scope,
                    )
                    if resolved_ident is None:
                        return False
                    canonical_target_address, _recipient_id, expected_keys = resolved_ident

                    if is_ops_weixin:
                        await cur.execute(
                            """
                            SELECT delivery_key, status
                            FROM dalton_channel_deliveries
                            WHERE delivery_key = ANY(%s)
                              AND kind = 'data_task'
                              AND run_id = %s
                              AND platform = %s
                              AND target_address = %s
                            """,
                            (
                                expected_keys,
                                norm_run_id,
                                platform,
                                canonical_target_address,
                            ),
                        )
                    else:
                        await cur.execute(
                            """
                            SELECT delivery_key, status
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
                    item_rows = await cur.fetchall()

            status_by_key = {
                str(ir["delivery_key"]): str(ir.get("status") or "").strip().lower()
                for ir in (item_rows or [])
            }
            if len(status_by_key) != expected_count or not all(
                status_by_key.get(k) == "sent" for k in expected_keys
            ):
                return False

            updated_outer = False
            async with row_conn.transaction():
                async with row_conn.cursor(row_factory=dict_row) as tx_cur:
                    await tx_cur.execute(
                        "SELECT pg_advisory_xact_lock(hashtext(%s))",
                        (f"dalton_reconcile:{norm_run_id}:{channel}:{target}",),
                    )
                    if is_ops_weixin:
                        await tx_cur.execute(
                            """
                            SELECT delivery_key, status
                            FROM dalton_channel_deliveries
                            WHERE delivery_key = ANY(%s)
                              AND kind = 'data_task'
                              AND run_id = %s
                              AND platform = %s
                              AND target_address = %s
                            """,
                            (
                                expected_keys,
                                norm_run_id,
                                platform,
                                canonical_target_address,
                            ),
                        )
                    else:
                        await tx_cur.execute(
                            """
                            SELECT delivery_key, status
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
                    tx_items = await tx_cur.fetchall()
                    tx_status_by_key = {
                        str(ir["delivery_key"]): str(ir.get("status") or "").strip().lower()
                        for ir in (tx_items or [])
                    }
                    if len(tx_status_by_key) != expected_count or not all(
                        tx_status_by_key.get(k) == "sent" for k in expected_keys
                    ):
                        return False

                    if allow_retry_candidate_statuses:
                        await tx_cur.execute(
                            """
                            UPDATE dalton_notify_deliveries
                            SET status = 'sent',
                                error_code = NULL,
                                updated_at = NOW()
                            WHERE execution_id = %s
                              AND channel = %s
                              AND target = %s
                              AND status IN ('pending', 'failed')
                            """,
                            (raw_exec_id, channel, target),
                        )
                    else:
                        await tx_cur.execute(
                            """
                            UPDATE dalton_notify_deliveries
                            SET status = 'sent',
                                error_code = NULL,
                                updated_at = NOW()
                            WHERE execution_id = %s
                              AND channel = %s
                              AND target = %s
                              AND (
                                  (
                                      status = 'pending'
                                      AND (
                                          error_code IS NULL
                                          OR COALESCE(error_code, '') = ''
                                          OR COALESCE(error_code, '') = ANY(%s)
                                      )
                                  )
                                  OR (
                                      status = 'failed'
                                      AND COALESCE(error_code, '') = 'attempts_exhausted'
                                  )
                              )
                            """,
                            (raw_exec_id, channel, target, eff_uncertain_codes),
                        )
                    if isinstance(tx_cur.rowcount, int) and tx_cur.rowcount > 0:
                        updated_outer = True
                        from src.dalton.database.automation_reports import (
                            is_automation_report_payload,
                            is_failure_alert_payload,
                        )

                        if not (
                            is_automation_report_payload(payload)
                            or is_failure_alert_payload(payload)
                        ):
                            await tx_cur.execute(
                                """
                                UPDATE dalton_data_task_runs r
                                SET notify_status = 'dispatched',
                                    outbox_payload = CASE
                                        WHEN jsonb_typeof(r.outbox_payload) = 'object'
                                         AND r.outbox_payload ? 'delivery_writeback'
                                         AND COALESCE(r.outbox_payload->>'writeback_status', '') IS DISTINCT FROM 'done'
                                        THEN jsonb_set(
                                            r.outbox_payload,
                                            '{writeback_status}',
                                            '"pending"'::jsonb,
                                            true
                                        )
                                        ELSE r.outbox_payload
                                    END,
                                    updated_at = NOW()
                                WHERE r.run_id = %s::uuid
                                  AND r.notify_status = 'pending_dispatch'
                                  AND EXISTS (
                                      SELECT 1
                                      FROM dalton_notify_deliveries d
                                      WHERE d.execution_id = %s
                                        AND d.status = 'sent'
                                  )
                                  AND NOT EXISTS (
                                      SELECT 1
                                      FROM dalton_notify_deliveries d
                                      WHERE d.execution_id = %s
                                        AND d.status NOT IN ('sent', 'skipped')
                                  )
                                """,
                                (norm_run_id, raw_exec_id, raw_exec_id),
                            )

            if updated_outer:
                if mark_delivery_fn is not None:
                    expected_st: str | tuple[str, ...] = (
                        raw_row_status
                        if raw_row_status in ("pending", "failed")
                        else ("pending", "failed")
                    )
                    await mark_delivery_fn(
                        raw_exec_id,
                        channel,
                        target,
                        status="sent",
                        error_code=None,
                        expected_status=expected_st,
                    )
                return True
    except asyncio.CancelledError:
        raise
    except Exception as row_exc:
        logger.warning(
            "Data-task uncertain delivery reconciliation skipped row execution_id=%s: error_type=%s",
            raw_exec_id,
            type(row_exc).__name__,
        )
    return False


async def reconcile_uncertain_data_task_deliveries(
    *,
    limit: int = 5,
    max_duration_s: float = 30.0,
    started_at: float | None = None,
    mark_delivery_fn: Callable[..., Awaitable[Any]] | None = None,
    conn: Any = None,
) -> int:
    """Read-only reconciliation of `dalton_notify_deliveries` rows against `dalton_channel_deliveries`.

    Remains active even after `attempt_count >= max_attempts` (including `pending` rows with
    `error_code IS NULL` or an uncertain code, and `failed` rows with `error_code = 'attempts_exhausted'`).
    Saved automation reports use the same scan. Never authorizes a claim, never invokes
    platform/gateway sends, never resets unknown items, and never increments `attempt_count`.
    Marks the outer row `sent` iff all expected items for
    the exact original `(run_id, owner_user_id, platform, canonical_target_address, recipient_id)`
    are durably `sent`.
    """
    eff_limit = max(1, int(limit or 5))
    t0 = started_at if started_at is not None else time.monotonic()
    uncertain_codes = sorted(UNCERTAIN_NOTIFY_ERROR_CODES)
    rotation_seed = str(time.time_ns())
    reconciled_count = 0

    try:
        async with get_db_connection(conn) as owned_conn:
            async with owned_conn.cursor(row_factory=dict_row) as cur:
                await cur.execute(
                    """
                    SELECT d.execution_id, d.automation_id, d.user_id,
                           d.channel, d.target, d.status, d.attempt_count,
                           d.error_code, d.payload_json
                    FROM dalton_notify_deliveries d
                    WHERE (
                        (
                            d.status = 'pending'
                            AND (
                                d.error_code IS NULL
                                OR COALESCE(d.error_code, '') = ''
                                OR COALESCE(d.error_code, '') = ANY(%s)
                            )
                        )
                        OR (
                            d.status = 'failed'
                            AND COALESCE(d.error_code, '') = 'attempts_exhausted'
                        )
                    )
                      AND (
                          d.automation_id LIKE 'data:%%'
                          OR (d.payload_json ->> 'route_key') LIKE 'data:%%'
                          OR COALESCE(d.payload_json ->> 'source', '') = 'automation_report'
                          OR COALESCE(d.payload_json ->> 'source', '') = 'automation_report_failure_alert'
                      )
                    ORDER BY
                        (
                            EXISTS (
                                SELECT 1
                                FROM dalton_channel_deliveries cd
                                WHERE cd.kind = 'data_task'
                                  AND cd.run_id = d.execution_id
                                  AND cd.user_id = d.user_id
                                  AND cd.platform = d.channel
                                  AND cd.status = 'sent'
                            )
                            AND NOT EXISTS (
                                SELECT 1
                                FROM dalton_channel_deliveries cd2
                                WHERE cd2.kind = 'data_task'
                                  AND cd2.run_id = d.execution_id
                                  AND cd2.user_id = d.user_id
                                  AND cd2.platform = d.channel
                                  AND cd2.status <> 'sent'
                            )
                        ) DESC,
                        md5(
                            COALESCE(d.execution_id, '') || ':' ||
                            COALESCE(d.channel, '') || ':' ||
                            COALESCE(d.target, '') || ':' || %s
                        ) ASC
                    LIMIT %s
                    """,
                    (uncertain_codes, rotation_seed, eff_limit),
                )
                candidates = await cur.fetchall()

        for row in candidates or []:
            if time.monotonic() - t0 >= max_duration_s:
                break

            if await reconcile_single_data_task_delivery_row(
                row,
                uncertain_codes=uncertain_codes,
                mark_delivery_fn=mark_delivery_fn,
                conn=conn,
                allow_retry_candidate_statuses=False,
            ):
                reconciled_count += 1
    except asyncio.CancelledError:
        raise
    except Exception as scan_exc:
        logger.warning(
            "Data-task uncertain delivery reconciliation scan failed: error_type=%s",
            type(scan_exc).__name__,
        )

    return reconciled_count
