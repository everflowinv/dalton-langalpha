"""`automation_report`: submit or read one original-card automation report.

Server identity comes from the turn config. A saved material batch is
delivered by its saved execution id. Confirmation is the saved delivery
status, never transport acceptance.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, tool

from src.dalton.access_tiers import is_internal_or_admin
from src.dalton.automations.report_continuation import (
    extract_automation_turn_identity,
)
from src.dalton.channels.outbound_gate import outbound_refusal
from src.dalton.company_identity import is_company_system_user
from src.dalton.database.automation_reports import (
    read_automation_report_status,
    report_card_sender,
    submit_automation_report,
)
from src.dalton.database.execution_data_gaps import (
    append_automation_execution_data_gaps,
)
from src.dalton.notify.dispatch import dispatch_automation_report

logger = logging.getLogger(__name__)

ReportAction = Literal["submit", "status", "gaps"]
_DISPATCH_PENDING = "dispatch_pending"
_UNCONFIRMED_STATUSES = frozenset({"pending", "unknown", "failed"})


def create_automation_report_tools() -> list[BaseTool]:
    """Build `[automation_report]` for internal and admin members."""

    @tool("automation_report")
    async def automation_report(
        action: ReportAction,
        report_run_id: str | None = None,
        material: str | None = None,
        cards: list[dict[str, Any]] | None = None,
        failure_text: str | None = None,
        text: str | None = None,
        gaps: list[dict[str, Any]] | None = None,
        *,
        config: RunnableConfig,
    ) -> str:
        """Submit Feishu Schema 2.0 cards, Markdown text, or failure text for this server-started automation, check its delivery status, or record missing data gaps.
        Available only to server-started automation runs for internal or admin members; in a chat, push cards with `dalton_card_push`. Reuse one report_run_id across retries of the same report.
        某个数据源取不到、或某几家公司没取到时，用 gaps 记下来，报告照常发。

        Args:
            action: "submit", "status", or "gaps".
            report_run_id: Stable ID for this report batch. Required for submit and status; optional for gaps.
            material: "yes" to save and send, or "no" / "no_change" / "no-change" to skip saving and sending. Required for submit.
            cards: Feishu Schema 2.0 cards. Provide exactly one of cards, text, or failure_text when material is "yes".
            failure_text: Plain-text failure notice. Mutually exclusive with cards and text.
            text: Markdown body up to 40,000 characters, delivered as plain text. Mutually exclusive with cards and failure_text.
            gaps: List of `{item, reason, source?}` missing-data entries to append to this execution. Required for gaps.

        Returns:
            JSON with batch status (`delivery_confirmed` is true only after all recipients succeed), status "card_invalid" with element errors, or recorded `data_gaps` for action "gaps".

        When status is "card_invalid", nothing was saved or sent; fix the reported elements and resubmit with the same report_run_id. Commit seen-state only when delivery_confirmed is true.

        送达确认：返回同时满足 `ok` 为 true、`delivery_confirmed` 为 true、`status` 为 `sent`，且 `report_run_id` 与 `content_kind`（内容类型）同本次提交一致，即视为送达。确认送达后，再写日志、归档、写快照或记录去重状态。
        先看返回的 `code`：`content_conflict`（这个 `report_run_id` 已保存另一份内容）或 `not_automation_run`（非自动化运行）时，立即结束本次提交，跳过查询、归档和快照，内容和 `report_run_id` 保持原样；`not_automation_run` 时在最终回复里说明本次为手动或非自动化触发，省略报告正文。
        返回 `quiet` 为 true（例如提交了 `material="no"`，或未配置失败告警目标 `no_failure_targets`）：跳过发送，直接结束本轮。
        投递未确认（以上情况之外）：用同一 `report_run_id` 调用一次 `action="status"`；仍未送达时，用同一 `report_run_id` 再提交一次，沿用原提交的内容字段和值；依然未送达就停止，保留草稿、原卡片和本地状态。内容已保存时，重试沿用这份内容，不换成 `failure_text`。
        技能另有约定时，以技能为准。
        """
        chosen = str(action or "").strip()
        identity = extract_automation_turn_identity(config)
        if identity is None:
            return _refuse(
                chosen or "submit",
                "not_automation_run",
                "This turn is not a server-started automation run.",
            )
        # A company task runs as the company identity, which reports as itself.
        if not (
            is_company_system_user(identity["user_id"])
            or await is_internal_or_admin(identity["user_id"])
        ):
            return _refuse(
                chosen or "submit",
                "not_allowed",
                "This account cannot use automation reports.",
            )
        if chosen == "gaps":
            try:
                result = await append_automation_execution_data_gaps(
                    user_id=identity["user_id"],
                    workspace_id=identity["workspace_id"],
                    thread_id=identity["thread_id"],
                    run_id=identity["run_id"],
                    automation_id=identity["turn_origin_automation_id"],
                    execution_id=identity["automation_execution_id"],
                    gaps=gaps,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "automation_report gaps failed: %s", type(exc).__name__
                )
                return _refuse(
                    "gaps",
                    "gaps_unavailable",
                    "The data gaps could not be recorded.",
                )
            return _dump(result, action="gaps")
        if chosen not in ("submit", "status"):
            return _refuse(
                chosen or "submit",
                "invalid_action",
                "action must be submit, status, or gaps.",
            )
        if not isinstance(report_run_id, str) or not report_run_id.strip():
            return _refuse(
                chosen,
                "invalid_report_run_id",
                "report_run_id is required for submit and status.",
            )
        if chosen == "status":
            try:
                result = await read_automation_report_status(
                    user_id=identity["user_id"],
                    workspace_id=identity["workspace_id"],
                    thread_id=identity["thread_id"],
                    run_id=identity["run_id"],
                    automation_id=identity["turn_origin_automation_id"],
                    execution_id=identity["automation_execution_id"],
                    report_run_id=report_run_id,
                    **_continuation_kwargs(identity),
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "automation_report status failed: %s", type(exc).__name__
                )
                return _refuse(
                    "status",
                    "report_unavailable",
                    "The saved report could not be read.",
                )
            return _dump(result, action="status")
        refusal = await outbound_refusal(config, identity["thread_id"])
        if refusal is not None:
            return _refuse("submit", *refusal)
        if not isinstance(material, str):
            return _refuse(
                "submit",
                "invalid_material",
                "material must be yes, no, no_change, or no-change.",
            )
        normalized_cards = cards
        card_warnings: list[str] = []
        sender = report_card_sender() if isinstance(cards, list) else None
        if sender is not None:
            prepared_cards = sender.prepare_cards(cards)
            normalized_cards, card_warnings = prepared_cards.cards, prepared_cards.warnings
            has_other_body = (
                (isinstance(failure_text, str) and bool(failure_text.strip()))
                or (isinstance(text, str) and bool(text.strip()))
            )
            if material == "yes" and normalized_cards and not has_other_body:
                card_errors = prepared_cards.errors
                if card_errors:
                    return _card_invalid(
                        report_run_id=report_run_id,
                        errors=card_errors,
                    )
        try:
            result = await submit_automation_report(
                user_id=identity["user_id"],
                workspace_id=identity["workspace_id"],
                thread_id=identity["thread_id"],
                run_id=identity["run_id"],
                automation_id=identity["turn_origin_automation_id"],
                execution_id=identity["automation_execution_id"],
                report_run_id=report_run_id,
                **_continuation_kwargs(identity),
                material=material,
                cards=normalized_cards,
                failure_text=failure_text,
                text=text,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("automation_report submit failed: %s", type(exc).__name__)
            return _refuse(
                "submit",
                "report_unavailable",
                "The report batch could not be saved.",
            )
        if not isinstance(result, Mapping):
            return _dump(result, action="submit")
        if result.get("ok") is not True or result.get("quiet") is True:
            return _dump(result, action="submit", warnings=card_warnings)
        saved_execution_id = str(result.get("execution_id") or "").strip()
        if not saved_execution_id:
            return _dump(result, action="submit", warnings=card_warnings)
        try:
            await dispatch_automation_report(saved_execution_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "automation_report dispatch failed: %s", type(exc).__name__
            )
            return _dump(
                _retain_saved_submit(result),
                action="submit",
                warnings=card_warnings,
            )
        try:
            refreshed = await read_automation_report_status(
                user_id=identity["user_id"],
                workspace_id=identity["workspace_id"],
                thread_id=identity["thread_id"],
                run_id=identity["run_id"],
                automation_id=identity["turn_origin_automation_id"],
                execution_id=identity["automation_execution_id"],
                report_run_id=report_run_id,
                **_continuation_kwargs(identity),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "automation_report status refresh failed: %s", type(exc).__name__
            )
            return _dump(
                _retain_saved_submit(result),
                action="submit",
                warnings=card_warnings,
            )
        if not isinstance(refreshed, Mapping):
            return _dump(
                _retain_saved_submit(result),
                action="submit",
                warnings=card_warnings,
            )
        return _dump(
            _merge_submit_delivery(result, refreshed),
            action="submit",
            warnings=card_warnings,
        )

    return [automation_report]


def _continuation_kwargs(identity: Mapping[str, str]) -> dict[str, str]:
    run = identity.get("continues_run_id")
    return {"continues_run_id": run} if run else {}


def _refuse(action: str, code: str, error: str) -> str:
    return json.dumps(
        {
            "ok": False,
            "action": action,
            "code": code,
            "delivery_confirmed": False,
            "error": error,
        },
        ensure_ascii=False,
    )


def _card_errors_summary(errors: Sequence[Any]) -> str:
    """One line per card error (its ``message``), then how to resubmit."""
    if not errors:
        return ""
    lines = [err.message for err in errors]
    lines.append("改好后用同一个 report_run_id 再提交。")
    return "\n".join(lines)


def _card_invalid(
    *,
    report_run_id: str,
    errors: Sequence[Any],
) -> str:
    return json.dumps(
        {
            "ok": False,
            "action": "submit",
            "status": "card_invalid",
            "code": "card_invalid",
            "delivery_confirmed": False,
            "report_run_id": report_run_id,
            "error": _card_errors_summary(errors),
            "errors": [err.to_dict() for err in errors],
        },
        ensure_ascii=False,
    )


def _dump(
    result: Any,
    *,
    action: str,
    warnings: Sequence[str] | None = None,
) -> str:
    if not isinstance(result, Mapping):
        return _refuse(action, "report_unavailable", "The report result could not be read.")
    payload = dict(result)
    if warnings and payload.get("ok") is True:
        payload["warnings"] = list(warnings)
    try:
        return json.dumps(payload, ensure_ascii=False)
    except (TypeError, ValueError):
        logger.warning("automation_report result was not JSON")
        return _refuse(action, "report_unavailable", "The report result could not be read.")


def _retain_saved_submit(saved: Mapping[str, Any]) -> dict[str, Any]:
    """Keep the committed batch when delivery cannot be confirmed yet.

    Storage already succeeded. A later sender or status-read failure must
    not flip that into a storage error or into transport acceptance.
    """
    retained = dict(saved)
    retained["ok"] = True
    retained["action"] = "submit"
    if (
        retained.get("delivery_confirmed") is True
        and str(retained.get("status") or "").strip() == "sent"
    ):
        return retained
    retained["delivery_confirmed"] = False
    status = str(retained.get("status") or "").strip()
    if status not in _UNCONFIRMED_STATUSES:
        retained["status"] = "pending"
    retained["dispatch_code"] = _DISPATCH_PENDING
    return retained


def _merge_submit_delivery(
    saved: Mapping[str, Any], refreshed: Mapping[str, Any]
) -> dict[str, Any]:
    """Copy durable delivery fields from the saved read onto the submit result.

    ``action``, ``created``, and the stored report identity stay on the
    submit result. A read that is not a found batch leaves the saved
    pending view, with a retry code and without transport acceptance.
    """
    if refreshed.get("ok") is not True or refreshed.get("found") is not True:
        return _retain_saved_submit(saved)
    merged = dict(saved)
    merged["action"] = "submit"
    if "created" in saved:
        merged["created"] = saved["created"]
    status = str(refreshed.get("status") or "").strip()
    confirmed = refreshed.get("delivery_confirmed") is True and status == "sent"
    if status in _UNCONFIRMED_STATUSES:
        confirmed = False
    merged["delivery_confirmed"] = confirmed
    if status:
        merged["status"] = status
    targets = refreshed.get("targets")
    if isinstance(targets, list):
        merged["targets"] = list(targets)
    results = refreshed.get("results")
    if isinstance(results, list):
        merged["results"] = [
            dict(item) if isinstance(item, Mapping) else item for item in results
        ]
    merged.pop("dispatch_code", None)
    return merged


__all__ = ["create_automation_report_tools"]
