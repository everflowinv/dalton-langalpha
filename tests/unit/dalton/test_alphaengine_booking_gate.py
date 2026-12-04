"""Unit tests for AlphaEngineConnector book_institution_meeting caller tier gate and param forwarding."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
RUNTIME_DIR = str(REPO_ROOT / "scripts" / "dalton" / "research_runtime")
if RUNTIME_DIR not in sys.path:
    sys.path.insert(0, RUNTIME_DIR)

from host_connectors.alphaengine import AlphaEngineConnector  # noqa: E402
from src.dalton.capabilities import CapabilityId  # noqa: E402
from src.dalton.research_host.auth import CURRENT_CALLER_IDENTITY, CallerIdentity  # noqa: E402


def _make_connector(tmp_path: Path, seen_requests: list[dict[str, Any]]) -> AlphaEngineConnector:
    own = tmp_path / "ownership.json"
    own.write_text(json.dumps({"alphaengine_target_owner": "research_host_8951"}), encoding="utf-8")

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen_requests.append(body)
        args = body["params"]["arguments"]
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "structuredContent": {
                        "dry_run": bool(args.get("dry_run")),
                        "submitted": not bool(args.get("dry_run")),
                        "content": "12 月 5 日 10:00\nT\nhttps://meeting.example.com/dm/a",
                    },
                    "isError": False,
                },
            },
        )

    ae = AlphaEngineConnector(
        cache_db=tmp_path / "cache.sqlite",
        usage_file=tmp_path / "usage.json",
        alphaengine_usage_file=tmp_path / "usage.jsonl",
        query_log_dir=tmp_path / "qlog",
        ownership_file=own,
        http_client_factory=lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    ae.initialize_from_ownership()
    return ae


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "caller",
    [
        None,
        CallerIdentity(verified=False, user="ext_1", tier="internal"),
        CallerIdentity(verified=True, user="ext_2", tier="external"),
    ],
)
async def test_external_or_unverified_caller_rejected_for_book_institution_meeting(
    tmp_path: Path,
    caller: CallerIdentity | None,
) -> None:
    seen: list[dict[str, Any]] = []
    ae = _make_connector(tmp_path, seen)
    tok = CURRENT_CALLER_IDENTITY.set(caller)
    try:
        res = await ae.call_tool(
            "book_institution_meeting",
            {
                "start_time": "2026-12-05T10:00:00",
                "topic": "芯片会议",
                "link": "https://meeting.example.com/dm/a",
                "dry_run": True,
            },
            active_caps=frozenset({CapabilityId.ALPHAENGINE}),
        )
        assert res["ok"] is False
        assert res["status"] == "forbidden"
        assert res["error_code"] == "forbidden"
        assert res["http_status"] == 403
        assert "无权预约" in res["error"]
        assert seen == []
    finally:
        CURRENT_CALLER_IDENTITY.reset(tok)
        await ae.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", ["internal", "admin"])
async def test_internal_and_admin_callers_allowed_and_top_level_dry_run_wins(
    tmp_path: Path,
    tier: str,
) -> None:
    seen: list[dict[str, Any]] = []
    ae = _make_connector(tmp_path, seen)
    caller = CallerIdentity(verified=True, user=f"u_{tier}", tier=tier)
    tok = CURRENT_CALLER_IDENTITY.set(caller)
    try:
        # Top-level dry_run=True MUST override nested params.dry_run=False
        res = await ae.call_tool(
            "book_institution_meeting",
            {
                "start_time": "2026-12-05T10:00:00",
                "topic": "芯片会议",
                "link": "https://meeting.example.com/dm/a",
                "dry_run": True,
                "force": False,
                "params": {"dry_run": False, "force": True},
            },
            active_caps=frozenset({CapabilityId.ALPHAENGINE}),
        )
        assert res["ok"] is True
        assert len(seen) == 1
        forwarded = seen[0]["params"]["arguments"]
        assert forwarded["dry_run"] is True
        assert forwarded["force"] is False
    finally:
        CURRENT_CALLER_IDENTITY.reset(tok)
        await ae.shutdown()


@pytest.mark.asyncio
async def test_unknown_timeout_result_passes_through_host_connector_without_error_masking(
    tmp_path: Path,
) -> None:
    own = tmp_path / "ownership.json"
    own.write_text(json.dumps({"alphaengine_target_owner": "research_host_8951"}), encoding="utf-8")
    seen: list[dict[str, Any]] = []

    unknown_payload = {
        "dry_run": False,
        "status": "unknown",
        "submitted": None,
        "uncertain": True,
        "confirmed": False,
        "deduplicated": False,
        "content": "12 月 5 日 10:00\n芯片会议\nhttps://meeting.example.com/dm/a",
        "start_time_beijing": "2026-12-05 10:00",
        "meeting_date": "2026-12-05",
        "topic": "芯片会议",
        "link_domain": "meeting.example.com",
        "task": None,
        "note": "The operation was aborted due to timeout",
        "message": "可能已提交，请先用 list_recording_tasks 核对再决定是否重试",
    }

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen.append(body)
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(unknown_payload, ensure_ascii=False)}],
                    "structuredContent": unknown_payload,
                    "isError": False,
                },
            },
        )

    ae = AlphaEngineConnector(
        cache_db=tmp_path / "cache.sqlite",
        usage_file=tmp_path / "usage.json",
        alphaengine_usage_file=tmp_path / "usage.jsonl",
        query_log_dir=tmp_path / "qlog",
        ownership_file=own,
        http_client_factory=lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    ae.initialize_from_ownership()
    caller = CallerIdentity(verified=True, user="u_internal", tier="internal")
    tok = CURRENT_CALLER_IDENTITY.set(caller)
    try:
        res = await ae.call_tool(
            "book_institution_meeting",
            {
                "start_time": "2026-12-05T10:00:00",
                "topic": "芯片会议",
                "link": "https://meeting.example.com/dm/a",
                "force": "false",
            },
            active_caps=frozenset({CapabilityId.ALPHAENGINE}),
        )
        assert res["ok"] is True
        assert res["status"] == "ok"
        sc = res["data"]["structuredContent"]
        assert sc["status"] == "unknown"
        assert sc["confirmed"] is False
        assert "error" not in sc
        assert sc["note"] == "The operation was aborted due to timeout"
        assert "list_recording_tasks" in sc["message"]
        # Non-boolean force="false" is normalized to False before forwarding
        assert seen[0]["params"]["arguments"]["force"] is False
    finally:
        CURRENT_CALLER_IDENTITY.reset(tok)
        await ae.shutdown()
