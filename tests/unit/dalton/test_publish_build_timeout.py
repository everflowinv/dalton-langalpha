"""Design §7.3: when audit execution itself fails (build timeout / extract timeout / call error),
`publish_report` degrades to `uncertain` and delivers the approval card to PM instead of
rejecting as `audit_failed` / `unverified` (来源里没有). `check_draft` still reports the error."""

from __future__ import annotations

from typing import Any
from unittest.mock import create_autospec

import pytest

from src.dalton.heavy_compute import HeavyComputeTimeout
from src.dalton.publish import service as service_mod
from src.dalton.publish.audit import AuditBuildTimeout, aaudit_draft
from src.dalton.publish.review import ReviewResult, ReviewVerdict


class _FakeBackend:
    def __init__(self, files: dict[str, str]) -> None:
        self.files = files
        self.writes: dict[str, str] = {}

    async def aread_text(self, path: str) -> str | None:
        return self.files.get(path)

    async def awrite_text(self, path: str, content: str) -> None:
        self.writes[path] = content


async def _noop(*args: Any, **kwargs: Any) -> Any:
    return None


async def _empty_list(*args: Any, **kwargs: Any) -> list[str]:
    return []


async def _fingerprint(*args: Any, **kwargs: Any) -> Any:
    return ("m", [], "v1", "cfgsha")


def _patch_common(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service_mod, "verify_workspace_access", _noop)
    monkeypatch.setattr(service_mod, "_load_workspace_provenance", _noop)
    monkeypatch.setattr(service_mod, "_load_referenced_model_cells", _noop)
    monkeypatch.setattr(service_mod, "_load_evidence_ref_bodies", _noop)
    monkeypatch.setattr(service_mod, "_check_unrecalculated_models", _empty_list)
    monkeypatch.setattr(service_mod, "resolve_audit_config_fingerprint", _fingerprint)
    monkeypatch.setattr(
        service_mod.db_knowledge,
        "latest_valid_version",
        create_autospec(service_mod.db_knowledge.latest_valid_version, return_value=None),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exc_factory,expected_inc",
    [
        (
            lambda: AuditBuildTimeout(
                "审计结果汇总超时，请重试（publish.audit_total_timeout_s 或机器负载可能需要调整）"
            ),
            "timeout",
        ),
        (
            lambda: HeavyComputeTimeout("audit.inputs_sha", 60.0),
            "timeout",
        ),
        (
            lambda: RuntimeError("LLM upstream 503 unavailable"),
            "llm_error",
        ),
    ],
)
async def test_run_publish_degrades_audit_failure_to_uncertain_for_pm(
    monkeypatch: pytest.MonkeyPatch,
    exc_factory: Any,
    expected_inc: str,
) -> None:
    """Audit timeout or call failure degrades to `uncertain` and proceeds to PM approval card,
    NEVER rejecting as `audit_failed` or `unverified` (来源里没有)."""
    transitions: list[tuple[Any, ...]] = []
    draft_text = "# 草稿\nRevenue $1,234 million。\n"
    state_row: dict[str, Any] = {
        "publish_request_id": "req-1",
        "workspace_id": "ws1",
        "user_id": "u1",
        "status": "auditing",
        "title": "T",
        "kind": "topic",
        "slug": "s",
        "draft_path": "drafts/d.md",
        "bundle_sha256": service_mod.compute_bundle_sha256(draft_text.encode("utf-8"), []),
    }

    async def _transition(req_id, from_statuses, to, **kwargs):
        transitions.append((req_id, from_statuses, to, kwargs))
        state_row["status"] = to
        if "audit" in kwargs:
            state_row["audit"] = kwargs["audit"]
        if "review" in kwargs:
            state_row["review"] = kwargs["review"]
        return dict(state_row)

    async def _raise_failure(*args: Any, **kwargs: Any) -> Any:
        raise exc_factory()

    backend = _FakeBackend({"drafts/d.md": draft_text})
    _patch_common(monkeypatch)
    monkeypatch.setattr(
        service_mod.db_publications,
        "resolve_thread_author_model",
        create_autospec(
            service_mod.db_publications.resolve_thread_author_model,
            return_value="m",
        ),
    )
    monkeypatch.setattr(
        service_mod.db_knowledge,
        "list_all_latest_for_workspace",
        create_autospec(
            service_mod.db_knowledge.list_all_latest_for_workspace,
            return_value={},
        ),
    )
    monkeypatch.setattr(
        service_mod.db_publications,
        "get_request",
        create_autospec(service_mod.db_publications.get_request, side_effect=lambda *_a, **_k: dict(state_row)),
    )
    monkeypatch.setattr(service_mod.db_publications, "transition", _transition)
    monkeypatch.setattr(
        service_mod, "aaudit_draft", create_autospec(aaudit_draft, side_effect=_raise_failure)
    )
    monkeypatch.setattr(
        service_mod,
        "run_review",
        create_autospec(
            service_mod.run_review,
            return_value=ReviewResult(
                status="done",
                verdict=ReviewVerdict(verdict="pass", summary="ok"),
                model="rev-m",
                family="claude",
            ),
        ),
    )
    monkeypatch.setattr(service_mod, "_append_agenda_pm_handoff", _noop)
    monkeypatch.setattr(service_mod, "_verify_referenced_model_sha256s", _noop)
    monkeypatch.setattr(service_mod, "_verify_core_two_round_language_review", _noop)

    captured_interrupt: dict[str, Any] = {}

    def _fake_interrupt(payload: dict[str, Any]) -> dict[str, Any]:
        captured_interrupt["payload"] = payload
        return {"decisions": [{"type": "reject", "message": "pm_reviewed"}]}

    monkeypatch.setattr(service_mod, "interrupt", create_autospec(service_mod.interrupt, side_effect=_fake_interrupt))

    await service_mod.run_publish(
        user_id="u1",
        workspace_id="ws1",
        thread_id="t1",
        tool_call_id="c1",
        draft_path="drafts/d.md",
        title="T",
        kind="topic",
        slug="s",
        request_id="req-1",
        author_model="m",
        backend=backend,
    )

    # First transition must be auditing -> reviewing (NOT audit_failed)
    assert transitions[0][1] == ("auditing",)
    assert transitions[0][2] == "reviewing"
    audit_payload = transitions[0][3]["audit"]
    assert audit_payload["unverified"] == 0
    assert audit_payload["contradicted"] == 0
    assert audit_payload["uncertain"] == 1
    assert audit_payload["labeling_incomplete"] is True
    assert audit_payload["uncertain_items"][0]["incomplete_reason"] == expected_inc

    # Approval card delivered to PM carries uncertain_items and zero unverified
    assert "payload" in captured_interrupt
    fig_summary = captured_interrupt["payload"]["action_requests"][0]["args"]["figure_summary"]
    assert fig_summary["uncertain"] == 1
    assert fig_summary["unverified"] == 0
    assert len(fig_summary["uncertain_items"]) == 1
    assert fig_summary["labeling_incomplete"] is True

    # Failed audit must never write a reusable whole-draft cache block or paragraph cache
    assert "<!-- dalton:audit-cache" not in backend.writes.get("drafts/d.audit.md", "")
    assert "drafts/d.audit.cache.json" not in backend.writes


@pytest.mark.asyncio
async def test_run_check_draft_reports_build_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tool-side entry answers ok=False with the wording instead of raising."""

    async def _raise_timeout(*args: Any, **kwargs: Any) -> Any:
        raise AuditBuildTimeout("审计结果汇总超时，请重试（负载或预算需调整）")

    backend = _FakeBackend({"drafts/d.md": "# 草稿\nRevenue $1,234 million。\n"})

    _patch_common(monkeypatch)
    monkeypatch.setattr(
        service_mod, "aaudit_draft", create_autospec(aaudit_draft, side_effect=_raise_timeout)
    )

    result = await service_mod.run_check_draft(
        workspace_id="ws1",
        draft_path="drafts/d.md",
        backend=backend,
        user_id="u1",
    )
    assert result["ok"] is False
    assert "审计结果汇总超时" in result["message"]
    assert backend.writes == {}
