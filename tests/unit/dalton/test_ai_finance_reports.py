"""Saved AI-finance daily, original card, and post-send seen state.

These checks stay on local files and fakes. They do not call a database,
an embedding API, or a delivery service.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import create_autospec
from zoneinfo import ZoneInfo

import httpx
import pytest

REAL_ASYNC_CLIENT = httpx.AsyncClient
REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DALTON = REPO_ROOT / "scripts" / "dalton"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
if str(SCRIPTS_DALTON) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DALTON))

import researchdata_bridge as rb  # noqa: E402
from scripts.dalton import ai_finance_reports as reports  # noqa: E402
from scripts.dalton import ai_finance_signals as signals  # noqa: E402
from src.dalton.access_tiers import is_internal_or_admin  # noqa: E402
from src.dalton.database import ai_finance as ai_finance_db  # noqa: E402
from src.dalton.database.automation_reports import (  # noqa: E402
    automation_report_content_sha256,
    lock_report_execution,
)
from src.dalton.settings import (  # noqa: E402
    get_ai_finance_owner_user_id,
    resolve_fund_automation_internal_target,
)
from src.dalton.tools import ai_finance_report_tools as report_tools  # noqa: E402
from src.dalton.tools import build_dalton_tools  # noqa: E402

HKT = ZoneInfo("Asia/Hong_Kong")
OWNER = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
OTHER = "99999999-9999-4999-8999-999999999999"
WORKSPACE = "22222222-2222-4222-8222-222222222222"
THREAD = "33333333-3333-4333-8333-333333333333"
RUN = "44444444-4444-4444-8444-444444444444"
AUTOMATION = "55555555-5555-4555-8555-555555555555"
EXECUTION = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
DATE = "2099-01-15"
THROUGH = "2099-01-14"
NEWS_KEY = "ab" * 32
ANCIENT_KEY = "cd" * 32
BRIDGE_TOKEN = "bridge-mcp-token-secret"
ADMIN_TOKEN = "bridge-admin-token-secret"
MARKER = "CRON_RECOVERED_OK"
MARKDOWN = "\n".join([
    "## 📊 AI + 金融投资日报",
    "",
    "### 今日要闻",
    "1. **标题** — 摘要。（[来源](https://example.com/a)）",
    "",
    "### GitHub AI 项目动量",
    "1. **[acme/alpha](https://github.com/acme/alpha)**（总 stars 2,590；日增 +1,053）",
    "项目直接对应开发者工具的采用。",
    "相关公开说明见仓库 README。",
    "",
    "### Earnings Calls：AI 的直接业务影响",
    "本轮没有达到入库标准的电话会。",
    "#### 跨日共性与新趋势",
    "与上一交易日相比没有新的跨日主题。",
    "",
    "### 来源说明",
    "新闻来自公开链接，GitHub 数字来自官方完成日桶。",
    "",
])
BUNDLE_KEYS = {
    "ok",
    "batch_id",
    "profile",
    "owner_user_id",
    "manifest_sha256",
    "bundle_hash",
    "generation",
    "compare_sha256",
    "outcome_sha256",
    "github_candidates",
    "earnings_scan",
    "github_decisions",
    "earnings_dispositions",
    "signal_records",
    "compare",
    "ingest",
    "stats",
}


@pytest.fixture(autouse=True)
def _clear_report_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DALTON_AI_FINANCE_FIRST_REPORT_DATE", raising=False)


def _canon(document: object) -> bytes:
    return json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode() + b"\n"


def _started() -> datetime:
    return datetime(2099, 1, 15, 20, 5, tzinfo=HKT)


def _broadcast_at() -> float:
    return _started().timestamp()


def _candidate(full_name: str = "acme/alpha") -> dict[str, Any]:
    return {
        "full_name": full_name,
        "history_verified": True,
        "report_eligible": True,
        "github": {"stars": 2590},
        "significance": {"breakout_score": 1.5},
        "momentum": {
            "daily_gain": 1053,
            "phase": "breakout",
            "complete_through": THROUGH,
            "daily_velocity_3d": 100.0,
            "gain_7d": 2000,
        },
    }


def _decisions(repos: list[str] | None = None) -> dict[str, Any]:
    names = ["acme/alpha"] if repos is None else repos
    return {
        "records": [{
            "repo": name,
            "decision": "include",
            "reason": "eligible and material",
            "readme_url": f"https://github.com/{name}",
            "displayed": True,
        } for name in names]
    }


def _write_prepared(root: Path, candidates: list[dict[str, Any]] | None = None) -> None:
    root.mkdir(parents=True, exist_ok=True)
    batch = root / "batches" / DATE
    batch.mkdir(parents=True)
    github_doc = {
        "version": 3,
        "complete_through": THROUGH,
        "continuing_hotspots": [],
        "candidates": [_candidate()] if candidates is None else candidates,
    }
    scan = {"coverage": {"ai_candidates": 0}, "candidates": []}
    github_bytes = _canon(github_doc)
    earnings_bytes = _canon(scan)
    (batch / "github_candidates.json").write_bytes(github_bytes)
    (batch / "earnings_scan.json").write_bytes(earnings_bytes)
    started = _started()
    manifest = {
        "schema": 1,
        "batch_id": DATE,
        "started_at": started.isoformat(),
        "window": {"timezone": "Asia/Hong_Kong", "start": started.isoformat(), "end": started.isoformat(), "hours": 24},
        "artifacts": {
            "github_candidates": {"path": "github_candidates.json", "sha256": hashlib.sha256(github_bytes).hexdigest()},
            "earnings_scan": {"path": "earnings_scan.json", "sha256": hashlib.sha256(earnings_bytes).hexdigest()},
        },
        "candidates": [],
    }
    manifest_bytes = _canon(manifest)
    (batch / "manifest.json").write_bytes(manifest_bytes)
    metadata = {
        "schema": 1,
        "batch_id": DATE,
        "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
        "stages": {
            "github": {"status": "complete", "artifact": "github_candidates.json", "sha256": hashlib.sha256(github_bytes).hexdigest()},
            "earnings": {"status": "complete", "artifact": "earnings_scan.json", "sha256": hashlib.sha256(earnings_bytes).hexdigest()},
        },
    }
    (batch / "metadata.json").write_bytes(_canon(metadata))
    clock = {
        "schema": 1,
        "batch_id": DATE,
        "started_at": started.isoformat(),
        "scheduled_at": started.replace(minute=0).isoformat(),
        "first_execution_id": EXECUTION,
        "owner_user_id": OWNER,
        "profile": "ai-finance-daily",
    }
    clocks = root / "batch_clocks"
    clocks.mkdir()
    (clocks / f"{DATE}.json").write_text(json.dumps(clock), encoding="utf-8")


def _save_bundle(root: Path, decisions: dict[str, Any] | None = None) -> dict[str, Any]:
    parsed = signals.parse_signal_request({
        "action": "save",
        "batch_id": DATE,
        "automation_execution_id": EXECUTION,
        "owner_user_id": OWNER,
        "user_id": OWNER,
        "workspace_id": WORKSPACE,
        "thread_id": THREAD,
        "profile": "ai-finance-daily",
        "github_decisions": _decisions() if decisions is None else decisions,
        "earnings_dispositions": {"records": []},
        "signal_records": {"records": []},
    })
    saved = signals.execute_signal(
        parsed,
        state_root=root,
        python_executable=None,
        embedding_model="gemini-embedding-2",
        embedding_dim=768,
        child_env=None,
    )
    assert saved["ok"] is True, saved
    return saved


def _freeze(root: Path) -> None:
    path = root / "signals" / DATE / "commit.json"
    commit = json.loads(path.read_text(encoding="utf-8"))
    directory = root / "signals" / DATE / "g" / commit["generation"]
    compare = {
        "search_modes": ["empty_history"],
        "history_embedding_status_before_ingest": "empty",
        "history_signals_before_ingest": 0,
        "history_embedded_signals_before_ingest": 0,
        "comparisons": [],
    }
    outcome = {
        "schema": 1,
        "bundle_hash": commit["bundle_hash"],
        "embedding_model": "gemini-embedding-2",
        "embedding_dim": 768,
        "ingest": {"inserted": 0, "updated": 0, "embedding_errors": []},
        "stats": {
            "signals": 0,
            "embedded_signals": 0,
            "embedded_signals_any_model": 0,
            "embedding_status": "empty",
            "embedding_coverage_pct": 0,
            "configured_embedding_model": "gemini-embedding-2",
            "configured_embedding_dim": 768,
            "signals_by_source": {},
            "signals_by_direction": {},
        },
    }
    compare_raw = _canon(compare)
    outcome_raw = _canon(outcome)
    (directory / "compare_result.json").write_bytes(compare_raw)
    (directory / "outcome.json").write_bytes(outcome_raw)
    commit["status"] = "ingested"
    commit["compare_sha256"] = hashlib.sha256(compare_raw).hexdigest()
    commit["outcome_sha256"] = hashlib.sha256(outcome_raw).hexdigest()
    path.write_bytes(_canon(commit))


def _ingested(
    tmp_path: Path,
    candidates: list[dict[str, Any]] | None = None,
    decisions: dict[str, Any] | None = None,
) -> Path:
    root = tmp_path / "state"
    _write_prepared(root, candidates)
    _save_bundle(root, decisions)
    _freeze(root)
    (root / "github_trending_history.json").write_bytes(b"pool-sentinel")
    return root


def _news(stamp: float = 1) -> dict[str, float]:
    return {NEWS_KEY: stamp}


def _save_daily(root: Path, markdown: str = MARKDOWN, news: dict[str, float] | None = None) -> dict[str, Any]:
    return reports.save_report(
        state_root=root,
        batch_id=DATE,
        owner_user_id=OWNER,
        markdown=markdown,
        news_events=_news() if news is None else news,
    )


def _commit(root: Path, saved: dict[str, Any]) -> dict[str, Any]:
    return reports.commit_report_seen(
        state_root=root,
        batch_id=DATE,
        owner_user_id=OWNER,
        body_sha256=saved["body_sha256"],
        content_sha256=saved["content_sha256"],
    )


def _signal_bytes(root: Path) -> dict[str, bytes]:
    commit = json.loads((root / "signals" / DATE / "commit.json").read_text(encoding="utf-8"))
    directory = root / "signals" / DATE / "g" / commit["generation"]
    names = (
        "commit.json",
        "github_decisions.json",
        "earnings_dispositions.json",
        "signal_records.json",
        "compare_result.json",
        "outcome.json",
    )
    found = {}
    for name in names:
        path = (root / "signals" / DATE / name) if name == "commit.json" else directory / name
        found[name] = path.read_bytes()
    return found


def test_signatures() -> None:
    for function in (signals.read_report_bundle, reports.save_report, reports.get_report, reports.commit_report_seen):
        for parameter in inspect.signature(function).parameters.values():
            assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    tool = report_tools.create_ai_finance_report_tools()[0]
    signature = inspect.signature(tool.coroutine)
    assert list(signature.parameters) == ["action", "batch_id", "markdown", "news_events", "config"]
    assert signature.parameters["config"].kind is inspect.Parameter.KEYWORD_ONLY
    assert signature.parameters["markdown"].default is None
    assert signature.parameters["news_events"].default is None


def test_read_report_bundle_returns_the_ingested_objects_without_paths(tmp_path: Path) -> None:
    root = _ingested(tmp_path)
    commit_path = root / "signals" / DATE / "commit.json"
    before = commit_path.read_bytes()
    bundle = signals.read_report_bundle(state_root=root, batch_id=DATE, owner_user_id=OWNER)
    assert bundle["ok"] is True
    assert BUNDLE_KEYS <= set(bundle)
    assert bundle["github_candidates"]["version"] == 3
    assert bundle["generation"]
    assert "started_at" in bundle
    assert str(root) not in json.dumps(bundle)
    assert "path" not in bundle
    assert commit_path.read_bytes() == before

    open_commit = json.loads(before.decode("utf-8"))
    open_commit["status"] = "open"
    commit_path.write_bytes(_canon(open_commit))
    not_ready = signals.read_report_bundle(state_root=root, batch_id=DATE, owner_user_id=OWNER)
    assert not_ready["ok"] is False
    assert not_ready["code"] == "not_ready"

    commit_path.write_bytes(before)
    compare = root / "signals" / DATE / "g" / bundle["generation"] / "compare_result.json"
    compare.write_bytes(compare.read_bytes() + b" ")
    corrupt = signals.read_report_bundle(state_root=root, batch_id=DATE, owner_user_id=OWNER)
    assert corrupt["ok"] is False
    assert corrupt["code"] == "commit_inconsistent"


def test_save_validates_the_daily_and_reuses_the_same_bytes(tmp_path: Path) -> None:
    root = _ingested(tmp_path)
    before = _signal_bytes(root)
    pool = (root / "github_trending_history.json").read_bytes()
    saved = _save_daily(root)
    assert saved["ok"] is True, saved
    assert saved["reused"] is False
    assert saved["action"] == "save"
    assert saved["report_run_id"] == f"ai-finance:{DATE}"
    assert saved["news_count"] == 1
    assert saved["github_count"] == 1
    assert saved["card"]["schema"] == "2.0"
    assert saved["card"]["header"]["title"]["content"] == f"📊 AI + 金融投资日报 — {DATE}"
    assert "跨日共性与新趋势" in json.dumps(saved["card"], ensure_ascii=False)
    official = automation_report_content_sha256(
        profile="ai-finance-daily",
        content_kind="cards",
        cards=[saved["card"]],
        failure_text=None,
    )
    assert saved["content_sha256"] == official
    assert _signal_bytes(root) == before
    assert (root / "github_trending_history.json").read_bytes() == pool
    assert not (root / "seen.json").exists()
    assert not (root / "github_seen.json").exists()

    again = _save_daily(root, news={NEWS_KEY: 99})
    assert again["ok"] is True
    assert again["reused"] is True
    assert again["body_sha256"] == saved["body_sha256"]
    changed = MARKDOWN.replace("官方完成日桶。", "官方完成日桶改。")
    conflict = _save_daily(root, markdown=changed)
    assert conflict["code"] == "content_conflict"
    assert (root / "reports" / DATE / "body.md").read_text(encoding="utf-8") == MARKDOWN
    assert _signal_bytes(root) == before

    bad = _save_daily(root, markdown=MARKDOWN.replace("+1,053", "+1"))
    assert bad["code"] == "report_invalid"
    assert bad["violation_count"] >= 1
    assert "GitHub displayed stars disagree with verified data: acme/alpha" in bad["violations"]
    dumped = json.dumps(bad)
    assert str(root) not in dumped
    assert "card" not in bad


def test_get_pages_the_saved_body(tmp_path: Path) -> None:
    root = _ingested(tmp_path)
    saved = _save_daily(root)
    page = reports.get_report(
        state_root=root,
        batch_id=DATE,
        owner_user_id=OWNER,
        offset=0,
        max_chars=20,
    )
    assert page["ok"] is True
    assert page["text"] == MARKDOWN[:20]
    assert page["next_offset"] == 20
    assert page["complete"] is False
    assert page["card"]["header"]["title"]["content"] == saved["card"]["header"]["title"]["content"]
    assert "state_root" not in page


def test_commit_seen_freezes_the_broadcast_and_prunes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "time", lambda: 10**12)
    root = _ingested(tmp_path)
    broadcast_at = _broadcast_at()
    recent = broadcast_at - 2 * 86400
    (root / "seen.json").write_bytes(_canon({
        NEWS_KEY: recent,
        ANCIENT_KEY: broadcast_at - 8 * 86400,
        "note": "keep-me",
    }))
    (root / "github_seen.json").write_bytes(_canon({
        "schema": 1,
        "repos": {
            "Acme/Alpha": {
                "last_ts": 10,
                "last_daily_gain": 1,
                "last_bucket": "quiet",
                "last_complete_through": "2099-01-01",
            },
            "stale/repo": {
                "last_ts": broadcast_at - 40 * 86400,
                "last_daily_gain": 1,
                "last_bucket": "quiet",
                "last_complete_through": "2098-01-01",
            },
        },
    }))
    saved = _save_daily(root)
    committed = _commit(root, saved)
    assert committed["ok"] is True, committed
    assert committed["seen_status"] == "complete"
    news = json.loads((root / "seen.json").read_text(encoding="utf-8"))
    assert news[NEWS_KEY] == recent
    assert ANCIENT_KEY not in news
    assert news["note"] == "keep-me"
    github = json.loads((root / "github_seen.json").read_text(encoding="utf-8"))
    assert github["schema"] == 1
    assert set(github["repos"]) == {"acme/alpha"}
    entry = github["repos"]["acme/alpha"]
    assert entry["last_ts"] == broadcast_at
    assert entry["last_ts"] != 10**12
    assert entry["last_daily_gain"] == 1053
    assert entry["last_bucket"] == "breakout"
    assert entry["last_complete_through"] == THROUGH
    assert (root / "github_trending_history.json").read_bytes() == b"pool-sentinel"


def test_newer_repo_state_survives_an_older_broadcast_and_a_repeat(tmp_path: Path) -> None:
    root = _ingested(tmp_path)
    saved = _save_daily(root)
    original = {
        "last_ts": 42.5,
        "last_daily_gain": 9,
        "last_bucket": "quiet",
        "last_complete_through": "2099-06-01",
    }
    (root / "github_seen.json").write_bytes(_canon({"repos": {"acme/alpha": original}}))
    first = _commit(root, saved)
    assert first["ok"] is True, first
    assert json.loads((root / "github_seen.json").read_text(encoding="utf-8"))["repos"]["acme/alpha"] == original
    second = _commit(root, saved)
    assert second["reused"] is True
    assert json.loads((root / "github_seen.json").read_text(encoding="utf-8"))["repos"]["acme/alpha"] == original


def test_seen_commit_resumes_after_each_interrupted_replace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _ingested(tmp_path)
    saved = _save_daily(root)
    broadcast_at = _broadcast_at()
    (root / "github_seen.json").write_bytes(_canon({
        "repos": {
            "kept/repo": {
                "last_ts": broadcast_at,
                "last_daily_gain": 1,
                "last_bucket": "quiet",
                "last_complete_through": "2099-01-01",
            }
        }
    }))
    real = reports._atomic_write
    fail = {"name": "github_seen.json"}

    def wrapped(path: Path, data: bytes) -> None:
        if path.name == fail["name"]:
            raise OSError("disk")
        real(path, data)

    monkeypatch.setattr(reports, "_atomic_write", wrapped)
    first = _commit(root, saved)
    assert first["code"] == "seen_incomplete"
    assert NEWS_KEY in json.loads((root / "seen.json").read_text(encoding="utf-8"))
    assert "acme/alpha" not in json.loads((root / "github_seen.json").read_text(encoding="utf-8"))["repos"]
    assert not (root / "reports" / DATE / "seen_commit.json").exists()

    fail["name"] = "seen_commit.json"
    second = _commit(root, saved)
    assert second["code"] == "seen_incomplete"
    github = json.loads((root / "github_seen.json").read_text(encoding="utf-8"))
    assert github["repos"]["acme/alpha"]["last_ts"] == broadcast_at
    assert github["repos"]["kept/repo"]["last_complete_through"] == "2099-01-01"
    assert not (root / "reports" / DATE / "seen_commit.json").exists()

    fail["name"] = ""
    third = _commit(root, saved)
    assert third["ok"] is True
    assert third["reused"] is False
    snapshot = (root / "github_seen.json").read_bytes()
    fourth = _commit(root, saved)
    assert fourth["reused"] is True
    assert (root / "github_seen.json").read_bytes() == snapshot


def test_corrupt_seen_and_symlink_are_not_replaced(tmp_path: Path) -> None:
    root = _ingested(tmp_path)
    saved = _save_daily(root)
    (root / "github_seen.json").write_text("{}\n", encoding="utf-8")
    rejected = _commit(root, saved)
    assert rejected["code"] == "commit_inconsistent"
    assert (root / "github_seen.json").read_text(encoding="utf-8") == "{}\n"
    (root / "github_seen.json").unlink()
    target = root / "news-target.json"
    target.write_text("{}\n", encoding="utf-8")
    (root / "seen.json").symlink_to(target)
    blocked = _commit(root, saved)
    assert blocked["code"] == "path_escape"
    assert (root / "seen.json").is_symlink()
    assert target.read_text(encoding="utf-8") == "{}\n"


def test_closed_date_does_not_save_or_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _ingested(tmp_path)
    monkeypatch.setenv("DALTON_AI_FINANCE_FIRST_REPORT_DATE", "2099-02-01")
    closed = _save_daily(root)
    assert closed["code"] == "report_date_closed"
    assert not (root / "reports").exists()
    monkeypatch.delenv("DALTON_AI_FINANCE_FIRST_REPORT_DATE")
    saved = _save_daily(root)
    monkeypatch.setenv("DALTON_AI_FINANCE_FIRST_REPORT_DATE", "2099-02-01")
    blocked = _commit(root, saved)
    assert blocked["code"] == "report_date_closed"
    assert not (root / "seen.json").exists()
    monkeypatch.setenv("DALTON_AI_FINANCE_FIRST_REPORT_DATE", "tomorrow")
    invalid = _save_daily(root)
    assert invalid["code"] == "config_invalid"


def test_product_sources_do_not_name_the_closed_calendar_day() -> None:
    for relative in (
        "scripts/dalton/ai_finance_reports.py",
        "scripts/dalton/ai_finance_signals.py",
        "src/dalton/tools/ai_finance_report_tools.py",
    ):
        assert "2026-11-11" not in (REPO_ROOT / relative).read_text(encoding="utf-8")


def test_renderer_imports_from_a_neutral_cwd(tmp_path: Path) -> None:
    script = (
        "import sys\n"
        "root, scripts, markdown = sys.argv[1:]\n"
        "sys.path = [item for item in sys.path if item not in {root, ''}]\n"
        "sys.path.insert(0, scripts)\n"
        "import ai_finance_reports\n"
        "card = ai_finance_reports.render_daily_card(markdown, '2099-01-15')\n"
        "title = card['header']['title']['content']\n"
        "assert title.endswith('2099-01-15'), title\n"
        "assert card['schema'] == '2.0'\n"
        "assert not any(name.startswith(('src.', 'harness', 'ptc_agent', 'structlog')) for name in sys.modules)\n"
    )
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c", script, str(REPO_ROOT), str(SCRIPTS_DALTON), MARKDOWN],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr


class _NullCM:
    async def __aenter__(self) -> _NullCM:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False


class _Cursor:
    def __init__(self, clock: dict[str, Any]) -> None:
        self.clock = clock

    async def __aenter__(self) -> _Cursor:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False

    async def execute(self, sql: str, params: Any = None) -> None:
        del sql, params

    async def fetchone(self) -> dict[str, Any]:
        return dict(self.clock)


class _Conn:
    def __init__(self, clock: dict[str, Any]) -> None:
        self.clock = clock

    def transaction(self) -> _NullCM:
        return _NullCM()

    def cursor(self, row_factory: Any = None) -> _Cursor:
        del row_factory
        return _Cursor(self.clock)


class _Pool:
    def __init__(self, clock: dict[str, Any]) -> None:
        self.clock = clock
        self.held = 0
        self.max_held = 0

    def __call__(self, conn: Any = None) -> Any:
        del conn
        pool = self

        class _CM:
            async def __aenter__(self) -> _Conn:
                if pool.held != 0:
                    raise RuntimeError("max_size=1 exhausted")
                pool.held += 1
                pool.max_held = max(pool.max_held, pool.held)
                return _Conn(pool.clock)

            async def __aexit__(self, *_args: object) -> bool:
                pool.held -= 1
                return False

        return _CM()


def _config(**overrides: Any) -> dict[str, Any]:
    configurable = {
        "user_id": OWNER.upper(),
        "workspace_id": WORKSPACE.upper(),
        "thread_id": THREAD.upper(),
        "run_id": RUN.upper(),
        "turn_origin_automation_id": AUTOMATION.upper(),
        "automation_execution_id": EXECUTION.upper(),
    }
    configurable.update(overrides)
    return {"configurable": configurable}


def _row() -> dict[str, Any]:
    return {
        "automation_execution_id": EXECUTION,
        "automation_id": AUTOMATION,
        "status": "running",
        "conversation_thread_id": THREAD,
        "conversation_response_id": RUN,
        "user_id": OWNER,
        "workspace_id": WORKSPACE,
        "metadata": {"report_profile": {"profile": "ai-finance-daily", "report_targets": ["feishu:chat:oc_test"], "failure_targets": []}},
    }


class _Delivery:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.queue: list[Any] = []

    async def coroutine(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        item = self.queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return str(item)


def _install(monkeypatch: pytest.MonkeyPatch, root: Path, *, through_bridge: bool = False) -> SimpleNamespace:
    clock = {"scheduled_at": _started().replace(minute=0), "started_at": _started()}
    pool = _Pool(clock)
    http_calls: list[dict[str, Any]] = []
    seen: list[dict[str, Any]] = []
    owner_value: list[str | None] = [OWNER]
    internal_open = [True]
    delivery = _Delivery()
    real_auth = ai_finance_db.authorize_ai_finance_execution

    async def _lock(cur: Any, execution_id: str, *, for_update: bool) -> dict[str, Any]:
        del cur
        assert for_update is False
        assert execution_id == EXECUTION
        return _row()

    async def _auth(**kwargs: Any) -> dict[str, Any]:
        seen.append(kwargs)
        return await real_auth(**kwargs)

    async def _internal(user_id: str | None) -> bool:
        return internal_open[0] and bool(user_id)

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        http_calls.append({"timeout": kwargs.get("timeout"), "trust_env": kwargs.get("trust_env"), "held": pool.held})

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            assert request.url.path == "/internal/ai-finance/report"
            assert "state_root" not in body
            parsed = reports.parse_report_request(body)
            result = reports.execute_report(parsed, state_root=root)
            if through_bridge:
                status, public = rb._ai_finance_report_response(result, failed_code="report_failed")
                return httpx.Response(status, json=public)
            status = 200 if result.get("ok") is True else 409
            if isinstance(result.get("code"), str) and (result["code"] == "unknown_field" or result["code"].startswith("invalid")):
                status = 400
            return httpx.Response(status, json=result)

        kwargs["transport"] = httpx.MockTransport(handler)
        return REAL_ASYNC_CLIENT(*args, **kwargs)

    monkeypatch.setattr(ai_finance_db, "get_db_connection", pool)
    monkeypatch.setattr(ai_finance_db, "lock_report_execution", create_autospec(lock_report_execution, side_effect=_lock))
    monkeypatch.setattr(report_tools, "authorize_ai_finance_execution", create_autospec(real_auth, side_effect=_auth))
    monkeypatch.setattr(report_tools, "is_internal_or_admin", create_autospec(is_internal_or_admin, side_effect=_internal))
    monkeypatch.setattr(report_tools, "get_ai_finance_owner_user_id", create_autospec(get_ai_finance_owner_user_id, side_effect=lambda: owner_value[0]))
    monkeypatch.setattr(
        report_tools,
        "resolve_fund_automation_internal_target",
        create_autospec(
            resolve_fund_automation_internal_target,
            return_value=("http://bridge.invalid", ADMIN_TOKEN, "X-Dalton-Bridge-Token"),
        ),
    )
    monkeypatch.setattr(report_tools.httpx, "AsyncClient", factory)
    monkeypatch.setattr(report_tools, "create_automation_report_tools", lambda: [delivery])
    return SimpleNamespace(
        pool=pool,
        http_calls=http_calls,
        seen=seen,
        owner_value=owner_value,
        internal_open=internal_open,
        delivery=delivery,
        tool=report_tools.create_ai_finance_report_tools()[0],
    )


def _pending() -> str:
    return json.dumps({"ok": True, "found": True, "status": "pending", "delivery_confirmed": False, "profile": "ai-finance-daily"})


def _sent(root: Path) -> str:
    saved = json.loads((root / "reports" / DATE / "report.json").read_text(encoding="utf-8"))
    return json.dumps({
        "ok": True,
        "found": True,
        "profile": "ai-finance-daily",
        "content_kind": "cards",
        "report_run_id": f"ai-finance:{DATE}",
        "content_sha256": saved["content_sha256"],
        "status": "sent",
        "delivery_confirmed": True,
        "execution_id": OTHER,
    })


@pytest.mark.asyncio
async def test_tool_gate_releases_the_database_before_http(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = _ingested(tmp_path)
    installed = _install(monkeypatch, root)
    missing = json.loads(await installed.tool.ainvoke({"action": "status", "batch_id": DATE}, config={"configurable": {}}))
    assert missing["code"] == "not_automation_run"
    installed.owner_value[0] = OTHER
    wrong = json.loads(await installed.tool.ainvoke({"action": "submit", "batch_id": DATE, "markdown": MARKDOWN, "news_events": _news()}, config=_config()))
    assert wrong["code"] == "not_allowed"
    installed.owner_value[0] = OWNER
    installed.internal_open[0] = False
    external = json.loads(await installed.tool.ainvoke({"action": "finalize", "batch_id": DATE}, config=_config()))
    assert external["code"] == "not_allowed"
    installed.internal_open[0] = True
    early = json.loads(await installed.tool.ainvoke({"action": "finalize", "batch_id": DATE, "markdown": "x"}, config=_config()))
    assert early["code"] == "invalid_request"
    assert installed.http_calls == []
    monkeypatch.setenv("DALTON_AI_FINANCE_FIRST_REPORT_DATE", "2099-02-01")
    closed = json.loads(await installed.tool.ainvoke({"action": "submit", "batch_id": DATE, "markdown": MARKDOWN, "news_events": _news()}, config=_config()))
    assert closed["code"] == "report_date_closed"
    assert installed.http_calls == []
    assert not (root / "reports").exists()


@pytest.mark.asyncio
async def test_submit_keeps_the_report_until_exact_delivery_and_finalize(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = _ingested(tmp_path)
    installed = _install(monkeypatch, root)
    installed.delivery.queue.extend([_pending(), _pending(), _pending()])
    pending = json.loads(await installed.tool.ainvoke(
        {"action": "submit", "batch_id": DATE, "markdown": MARKDOWN, "news_events": _news()},
        config=_config(),
    ))
    assert pending["code"] == "report_unconfirmed"
    assert pending["delivery_confirmed"] is False
    assert pending["status"] == "pending"
    assert "marker" not in pending
    assert "card" not in pending
    assert installed.pool.held == 0
    assert installed.http_calls[0]["held"] == 0
    assert installed.http_calls[0]["trust_env"] is False
    assert installed.http_calls[0]["timeout"] == 30.0
    assert installed.http_calls[1]["timeout"] == 60.0
    submit_call = installed.delivery.calls[1]
    assert submit_call["action"] == "submit"
    assert submit_call["material"] == "yes"
    assert submit_call["report_run_id"] == f"ai-finance:{DATE}"
    assert submit_call["cards"] == [json.loads((root / "reports" / DATE / "card.json").read_text(encoding="utf-8"))]
    assert not (root / "seen.json").exists()
    body = (root / "reports" / DATE / "body.md").read_bytes()

    installed.delivery.queue.append(asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await installed.tool.ainvoke({"action": "status", "batch_id": DATE}, config=_config())
    assert (root / "reports" / DATE / "body.md").read_bytes() == body
    assert not (root / "seen.json").exists()

    installed.delivery.queue.extend([
        json.dumps({"ok": True, "status": "unknown", "delivery_confirmed": False}),
        _pending(),
        _pending(),
    ])
    unknown = json.loads(await installed.tool.ainvoke({"action": "submit", "batch_id": DATE}, config=_config()))
    assert unknown["delivery_confirmed"] is False
    assert (root / "reports" / DATE / "body.md").read_bytes() == body

    hold = json.dumps({
        "ok": True,
        "profile": "other",
        "content_kind": "cards",
        "report_run_id": f"ai-finance:{DATE}",
        "content_sha256": "c" * 64,
        "status": "sent",
        "delivery_confirmed": True,
    })
    calls_before = len(installed.delivery.calls)
    installed.delivery.queue.append(hold)
    unconfirmed = json.loads(await installed.tool.ainvoke({"action": "finalize", "batch_id": DATE}, config=_config()))
    assert unconfirmed["code"] == "report_unconfirmed"
    assert len(installed.delivery.calls) == calls_before + 1
    assert not (root / "github_seen.json").exists()

    installed.delivery.queue.extend([_sent(root), _sent(root), _sent(root)])
    sent = json.loads(await installed.tool.ainvoke({"action": "submit", "batch_id": DATE}, config=_config()))
    assert sent["code"] == "seen_pending"
    assert sent["delivery_confirmed"] is True
    assert "marker" not in sent
    assert not (root / "seen.json").exists()
    final = json.loads(await installed.tool.ainvoke({"action": "finalize", "batch_id": DATE}, config=_config()))
    assert final["marker"] == MARKER
    assert final["delivery_confirmed"] is True
    assert final["seen_status"] == "complete"
    assert final["status"] == "sent"
    seen = json.loads((root / "seen.json").read_text(encoding="utf-8"))
    github = json.loads((root / "github_seen.json").read_text(encoding="utf-8"))
    assert seen[NEWS_KEY] == _broadcast_at()
    assert github["repos"]["acme/alpha"]["last_ts"] == _broadcast_at()
    repeat = json.loads(await installed.tool.ainvoke({"action": "finalize", "batch_id": DATE}, config=_config()))
    assert repeat["marker"] == MARKER
    assert repeat["reused"] is True
    assert json.loads((root / "github_seen.json").read_text(encoding="utf-8")) == github


@pytest.mark.asyncio
async def test_hash_mismatch_does_not_submit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = _ingested(tmp_path)
    installed = _install(monkeypatch, root)
    monkeypatch.setattr(report_tools, "automation_report_content_sha256", lambda **kwargs: "ab" * 32)
    result = json.loads(await installed.tool.ainvoke(
        {"action": "submit", "batch_id": DATE, "markdown": MARKDOWN, "news_events": _news()},
        config=_config(),
    ))
    assert result["code"] == "state_corrupt"
    assert installed.delivery.calls == []
    assert (root / "reports" / DATE / "body.md").read_text(encoding="utf-8") == MARKDOWN
    assert not (root / "seen.json").exists()


@pytest.mark.parametrize("role", ["analyst", "chief_of_staff"])
@pytest.mark.parametrize("tier", ["internal", "admin", None])
def test_report_tool_mounts_for_internal_admin_and_unresolved_tier(role: str, tier: str | None) -> None:
    auto_names = {
        item.name
        for item in build_dalton_tools(role, user_tier=tier, is_automation_turn=True)
    }
    assert "ai_finance_report" in auto_names
    normal_names = {item.name for item in build_dalton_tools(role, user_tier=tier)}
    assert "ai_finance_report" not in normal_names


@pytest.mark.parametrize("role", ["analyst", "chief_of_staff"])
def test_external_tier_does_not_mount_the_report_tool(role: str) -> None:
    names = {
        item.name
        for item in build_dalton_tools(role, user_tier="external", is_automation_turn=True)
    }
    assert "ai_finance_report" not in names


def _bridge(monkeypatch: pytest.MonkeyPatch, home: Path, config: Path) -> rb.ResearchDataBridge:
    env_file = home / "bridge.env"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text("DALTON_TEST=1\n", encoding="utf-8")
    monkeypatch.setenv("DALTON_BRIDGE_ENV_FILE", str(env_file))
    monkeypatch.setenv("DALTON_BRIDGE_TOKEN", BRIDGE_TOKEN)
    monkeypatch.setenv("DALTON_BRIDGE_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("DALTON_BRIDGE_USAGE_FILE", str(home / "usage.json"))
    monkeypatch.setenv("DALTON_AI_FINANCE_OWNER_USER_ID", OWNER)
    monkeypatch.setenv("DALTON_AI_FINANCE_CONFIG", str(config))
    monkeypatch.delenv("FEISHU_APP_ID", raising=False)
    monkeypatch.delenv("FEISHU_APP_SECRET", raising=False)
    return rb.ResearchDataBridge(rb.BridgeConfig())


def _report_body(action: str, **extra: Any) -> dict[str, Any]:
    payload = {
        "action": action,
        "batch_id": DATE,
        "automation_execution_id": EXECUTION,
        "owner_user_id": OWNER,
        "user_id": OWNER,
        "workspace_id": WORKSPACE,
        "thread_id": THREAD,
        "profile": "ai-finance-daily",
    }
    payload.update(extra)
    return payload


async def _drive(bridge: rb.ResearchDataBridge, *, body: bytes, token: str | None, method: str = "POST") -> tuple[int, dict[str, Any]]:
    header_lines = ["Host: 127.0.0.1", "Content-Type: application/json"]
    if token:
        header_lines.append(f"Authorization: Bearer {token}")
    raw = (
        f"{method} /internal/ai-finance/report HTTP/1.1\r\n"
        + "\r\n".join(header_lines)
        + f"\r\nContent-Length: {len(body)}\r\n\r\n"
    ).encode() + body
    reader = asyncio.StreamReader()
    reader.feed_data(raw)
    reader.feed_eof()
    writer = create_autospec(asyncio.StreamWriter, instance=True)
    await rb._handle_client(bridge, reader, writer)
    written = b"".join(call.args[0] for call in writer.write.call_args_list)
    status = int(written.split(b"\r\n", 1)[0].decode("utf-8").split(" ")[1])
    parsed = json.loads(written.split(b"\r\n\r\n", 1)[1].decode("utf-8"))
    return status, parsed


@pytest.mark.asyncio
async def test_admin_report_route_saves_and_hides_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = _ingested(tmp_path)
    config = tmp_path / "operator.json"
    config.write_text(json.dumps({"state_root": str(root)}), encoding="utf-8")
    bridge = _bridge(monkeypatch, tmp_path / "home", config)
    denied, denied_body = await _drive(bridge, body=b"{}", token=None)
    assert denied == 401
    forbidden, forbidden_body = await _drive(bridge, body=b"{}", token=BRIDGE_TOKEN)
    assert forbidden == 403
    assert denied_body["ok"] is False
    assert forbidden_body["ok"] is False
    method, method_body = await _drive(bridge, body=b"{}", token=ADMIN_TOKEN, method="GET")
    assert method == 405
    assert method_body == {"ok": False, "error": "Method Not Allowed"}
    extra = _report_body("save", markdown=MARKDOWN, news_events=_news(), shell="rm")
    rejected, rejected_body = await _drive(bridge, body=json.dumps(extra).encode(), token=ADMIN_TOKEN)
    assert rejected == 400
    assert rejected_body["code"] == "unknown_field"
    assert str(root) not in json.dumps(rejected_body)
    status, payload = await _drive(
        bridge,
        body=json.dumps(_report_body("save", markdown=MARKDOWN, news_events=_news())).encode(),
        token=ADMIN_TOKEN,
    )
    assert status == 200, payload
    assert payload["card"]["schema"] == "2.0"
    assert payload["owner_user_id"] == OWNER
    assert str(root) not in json.dumps(payload)
    page_status, page = await _drive(
        bridge,
        body=json.dumps(_report_body("get", offset=0, max_chars=12)).encode(),
        token=ADMIN_TOKEN,
    )
    assert page_status == 200
    assert page["text"] == MARKDOWN[:12]
    assert "state_root" not in page
    commit_status, committed = await _drive(
        bridge,
        body=json.dumps(_report_body(
            "commit_seen",
            body_sha256=payload["body_sha256"],
            content_sha256=payload["content_sha256"],
        )).encode(),
        token=ADMIN_TOKEN,
    )
    assert commit_status == 200, committed
    assert committed["seen_status"] == "complete"
    assert "card" not in committed
    assert str(root) not in json.dumps(committed)


@pytest.mark.asyncio
async def test_initial_submit_returns_validation_details_without_sending(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = _ingested(tmp_path)
    installed = _install(monkeypatch, root)
    result = json.loads(await installed.tool.ainvoke(
        {"action": "submit", "batch_id": DATE, "markdown": "# Incomplete report", "news_events": _news()},
        config=_config(),
    ))
    assert result["code"] == "report_invalid"
    assert result["ok"] is False
    assert result["violations"]
    assert result["violation_count"] >= len(result["violations"])
    assert all(len(item) <= 180 for item in result["violations"])
    assert installed.delivery.calls == []
    assert not (root / "reports" / DATE / "report.json").exists()
    assert not (root / "seen.json").exists()


_FEEDBACK_REPOS = (
    "acme/alpha",
    "acme/beta",
    "tokenizers/foo",
    "secretflow/secretflow",
    "org/api_key_tool",
)


def _public_violation_layers(text: str) -> tuple[str, str, str]:
    host = reports._safe_violation(text)
    bridge = rb._ai_finance_report_violations({"violations": [text]})
    tool = report_tools._bounded_violations([text])
    return host, bridge[0] if bridge else "", tool[0] if tool else ""


def _mismatch_daily(repos: tuple[str, ...] | list[str]) -> str:
    items: list[str] = []
    for index, repo in enumerate(repos, 1):
        items.extend([
            f"{index}. **[{repo}](https://github.com/{repo})**（总 stars 2,590；日增 +1）",
            "项目直接对应开发者工具的采用。",
            "相关公开说明见仓库 README。",
            "",
        ])
    return "\n".join([
        "## 📊 AI + 金融投资日报",
        "",
        "### 今日要闻",
        "1. **标题** — 摘要。（[来源](https://example.com/a)）",
        "",
        "### GitHub AI 项目动量",
        *items,
        "### Earnings Calls：AI 的直接业务影响",
        "本轮没有达到入库标准的电话会。",
        "#### 跨日共性与新趋势",
        "与上一交易日相比没有新的跨日主题。",
        "",
        "### 来源说明",
        "新闻来自公开链接，GitHub 数字来自官方完成日桶。",
        "",
    ])


def test_public_violations_keep_repo_names_and_drop_paths() -> None:
    listed = (
        "GitHub candidates missing relevance review: "
        "acme/alpha, acme/beta, tokenizers/foo, secretflow/secretflow, org/api_key_tool"
    )
    assert _public_violation_layers(listed) == (listed, listed, listed)
    for repo in _FEEDBACK_REPOS:
        text = f"GitHub displayed stars disagree with verified data: {repo}"
        assert _public_violation_layers(text) == (text, text, text)
    hostile = (
        "GitHub displayed stars disagree with verified data: org/api_key_tool "
        "missing file: /Users/everflow/secret/report.md "
        "also ~/private/token.txt "
        "and /tmp/ai-finance/daily.md "
        r"and C:\Users\everflow\secret\a.json "
        r"and D:/tmp/secret/a "
        r"and \\server\share\secret\x "
        "api_key=sk-live-0123456789abcdef token=supersecretvalue "
        "Bearer deadbeefdeadbeef"
    )
    for layer in _public_violation_layers(hostile):
        assert "org/api_key_tool" in layer
        assert len(layer) <= 180
        assert "\\" not in layer
        for needle in (
            "/Users",
            "/tmp",
            "~/",
            "C:",
            "D:",
            "server",
            "sk-live",
            "api_key=",
            "supersecretvalue",
            "deadbeef",
            "token.txt",
            "secret/report",
        ):
            assert needle not in layer, needle
    slashy = "see foo/bar/baz and ./secret and ../token before acme/alpha"
    assert _public_violation_layers(slashy) == (
        "see and and before acme/alpha",
        "see and and before acme/alpha",
        "see and and before acme/alpha",
    )
    assert _public_violation_layers("https://github.com/tokenizers/foo") == ("", "", "")
    long = "GitHub displayed stars disagree with verified data: acme/alpha " + ("pad " * 80)
    for layer in _public_violation_layers(long):
        assert layer.startswith("GitHub displayed stars disagree with verified data: acme/alpha")
        assert "acme/alpha" in layer
        assert len(layer) <= 180
    items = [f"GitHub displayed stars disagree with verified data: acme/repo{index}" for index in range(9)]
    host_list = reports._invalid(DATE, items)
    bridge_list = rb._ai_finance_report_violations({"violations": items})
    tool_list = report_tools._bounded_violations(items)
    assert host_list["violation_count"] == 9
    assert len(host_list["violations"]) == 8
    assert bridge_list == tool_list == host_list["violations"]
    assert host_list["violations"][0] == items[0]
    assert all("acme/repo8" not in item for item in host_list["violations"])
    assert all(len(item) <= 180 for item in host_list["violations"])


@pytest.mark.asyncio
async def test_star_mismatch_submit_keeps_repo_identity_without_sending(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repos = list(_FEEDBACK_REPOS)
    root = _ingested(tmp_path, [_candidate(name) for name in repos], _decisions(repos))
    installed = _install(monkeypatch, root, through_bridge=True)
    result = json.loads(await installed.tool.ainvoke(
        {
            "action": "submit",
            "batch_id": DATE,
            "markdown": _mismatch_daily(repos),
            "news_events": _news(),
        },
        config=_config(),
    ))
    assert result["ok"] is False
    assert result["code"] == "report_invalid"
    assert result["delivery_confirmed"] is False
    assert "card" not in result
    for repo in repos:
        assert f"GitHub displayed stars disagree with verified data: {repo}" in result["violations"]
    assert len(result["violations"]) <= 8
    assert result["violation_count"] >= len(repos)
    assert all(len(item) <= 180 for item in result["violations"])
    assert installed.delivery.calls == []
    assert not (root / "reports" / DATE / "report.json").exists()
    assert not (root / "reports" / DATE / "body.md").exists()
    assert not (root / "seen.json").exists()
    assert not (root / "github_seen.json").exists()
    dumped = json.dumps(result)
    assert str(root) not in dumped
    assert "/Users" not in dumped
    assert "~/" not in dumped


@pytest.mark.asyncio
async def test_ai_finance_oversized_report_splits_and_submits_compliant_cards(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """ai_finance_reports + ai_finance_report_tools split oversized >30KB dailies into compliant cards."""
    from src.dalton.data_jobs.notification_payloads import (
        FEISHU_CARD_MAX_BYTES,
        feishu_card_gateway_utf8_bytes,
    )

    base_md = MARKDOWN
    filler_lines = [
        f"{idx}. 补充跟踪条目：AI 金融大模型推理成本下降、云厂资本开支上行与风控系统改造分析详情。"
        for idx in range(1, 280)
    ]
    oversized_md = base_md.replace(
        "### 来源说明",
        "#### 补充产业细节（折叠）\n" + "\n".join(filler_lines) + "\n\n### 来源说明",
    )
    cards = reports.render_daily_cards(oversized_md, DATE)
    assert len(cards) >= 2
    for card_item in cards:
        assert feishu_card_gateway_utf8_bytes(card_item) <= FEISHU_CARD_MAX_BYTES

    # Verify ai_finance_report_tools splits an oversized single card from an older host payload too
    oversized_single = reports.render_daily_card(oversized_md, DATE)
    assert feishu_card_gateway_utf8_bytes(oversized_single) > FEISHU_CARD_MAX_BYTES
    saved_stub = {
        "batch_id": DATE,
        "report_run_id": f"ai-finance:{DATE}",
        "body_sha256": hashlib.sha256(oversized_md.encode("utf-8")).hexdigest(),
        "content_sha256": reports.card_content_sha256([oversized_single]),
        "seen_status": "pending",
        "reused": False,
        "card": oversized_single,
        "cards": [oversized_single],
    }
    split_for_submit = report_tools._cards_to_submit(saved_stub)
    assert len(split_for_submit) >= 2
    for c in split_for_submit:
        assert feishu_card_gateway_utf8_bytes(c) <= FEISHU_CARD_MAX_BYTES

    called_actions: list[dict[str, Any]] = []
    submitted_once = False

    async def fake_call_report(**kwargs: Any) -> dict[str, Any]:
        nonlocal submitted_once
        called_actions.append(dict(kwargs))
        if kwargs.get("action") == "submit":
            submitted_once = True
            return {"ok": True, "action": "submit"}
        if not submitted_once:
            return {"ok": True, "found": False, "delivery_confirmed": False}
        expected_sha = report_tools._official_hash(split_for_submit)
        return {
            "ok": True,
            "found": True,
            "profile": reports.PROFILE,
            "content_kind": "cards",
            "report_run_id": f"ai-finance:{DATE}",
            "content_sha256": expected_sha,
            "status": "sent",
            "delivery_confirmed": True,
        }

    monkeypatch.setattr(report_tools, "_call_report", fake_call_report)
    out = json.loads(await report_tools._finish("submit", _config(), saved_stub))
    assert out["ok"] is True
    assert out["delivery_confirmed"] is True
    submit_calls = [c for c in called_actions if c.get("action") == "submit"]
    assert len(submit_calls) == 1
    assert len(submit_calls[0]["cards"]) == len(split_for_submit)


@pytest.mark.asyncio
async def test_ai_finance_finish_confirms_sent_when_card_contains_inline_code_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import create_autospec

    from src.dalton.access_tiers import is_internal_or_admin
    from src.dalton.database.automation_reports import (
        automation_report_content_sha256,
        read_automation_report_status,
        submit_automation_report,
    )
    from src.dalton.notify.dispatch import dispatch_automation_report
    from src.dalton.tools import ai_finance_report_tools as af_tools
    from src.dalton.tools import automation_report_tools as auto_tools

    md = MARKDOWN.replace("### 来源说明", "核心指标 `16,956.0`（`+46.7%`）。\n\n### 来源说明")
    cards = reports.render_daily_cards(md, DATE)
    assert "`16,956.0`" in json.dumps(cards, ensure_ascii=False)
    saved_stub = {
        "batch_id": DATE,
        "report_run_id": f"ai-finance:{DATE}",
        "body_sha256": hashlib.sha256(md.encode("utf-8")).hexdigest(),
        "content_sha256": reports.card_content_sha256(cards),
        "seen_status": "pending",
        "reused": False,
        "card": cards[0],
        "cards": cards,
    }

    stored: dict[str, Any] = {}

    async def _fake_submit(**kwargs: Any) -> dict[str, Any]:
        forwarded_cards = kwargs["cards"]
        digest = automation_report_content_sha256(
            profile=reports.PROFILE,
            content_kind="cards",
            cards=forwarded_cards,
            failure_text=None,
        )
        stored["report_run_id"] = kwargs["report_run_id"]
        stored["content_sha256"] = digest
        stored["execution_id"] = kwargs["execution_id"]
        return {
            "ok": True,
            "action": "submit",
            "quiet": False,
            "report_run_id": kwargs["report_run_id"],
            "profile": reports.PROFILE,
            "content_kind": "cards",
            "content_sha256": digest,
            "execution_id": kwargs["execution_id"],
            "delivery_confirmed": False,
            "status": "pending",
            "targets": ["feishu:chat:oc_af"],
            "created": True,
        }

    async def _fake_status(**kwargs: Any) -> dict[str, Any]:
        if not stored:
            return {
                "ok": True,
                "action": "status",
                "found": False,
                "delivery_confirmed": False,
            }
        return {
            "ok": True,
            "action": "status",
            "quiet": False,
            "found": True,
            "report_run_id": stored["report_run_id"],
            "profile": reports.PROFILE,
            "content_kind": "cards",
            "content_sha256": stored["content_sha256"],
            "execution_id": stored["execution_id"],
            "delivery_confirmed": True,
            "status": "sent",
            "targets": ["feishu:chat:oc_af"],
        }

    monkeypatch.setattr(
        auto_tools,
        "submit_automation_report",
        create_autospec(submit_automation_report, side_effect=_fake_submit),
    )
    monkeypatch.setattr(
        auto_tools,
        "read_automation_report_status",
        create_autospec(read_automation_report_status, side_effect=_fake_status),
    )
    monkeypatch.setattr(
        auto_tools,
        "dispatch_automation_report",
        create_autospec(
            dispatch_automation_report,
            return_value={"ok": True, "delivery_confirmed": True, "status": "sent"},
        ),
    )
    monkeypatch.setattr(
        auto_tools,
        "is_internal_or_admin",
        create_autospec(is_internal_or_admin, return_value=True),
    )

    out = json.loads(await af_tools._finish("submit", _config(), saved_stub))
    assert out["ok"] is True
    assert out["status"] == "sent"
    assert out["delivery_confirmed"] is True
    assert out["code"] == "seen_pending"


@pytest.mark.asyncio
async def test_ai_finance_oversized_legacy_card_status_uses_report_card_sender_digest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Oversized legacy card status checks digest against split cards via report_card_sender."""
    from src.dalton.channels.feishu import FeishuCardSender
    from src.dalton.database.automation_reports import report_card_sender

    filler_lines = [
        f"{idx}. 补充跟踪条目：AI 金融大模型推理成本下降、云厂资本开支上行与风控系统改造分析详情。"
        for idx in range(1, 280)
    ]
    oversized_md = MARKDOWN.replace(
        "### 来源说明",
        "#### 补充产业细节（折叠）\n" + "\n".join(filler_lines) + "\n\n### 来源说明",
    )
    oversized_single = reports.render_daily_card(oversized_md, DATE)
    legacy_sha = reports.card_content_sha256([oversized_single])
    saved_stub = {
        "batch_id": DATE,
        "report_run_id": f"ai-finance:{DATE}",
        "body_sha256": hashlib.sha256(oversized_md.encode("utf-8")).hexdigest(),
        "content_sha256": legacy_sha,
        "seen_status": "pending",
        "reused": False,
        "card": oversized_single,
        "cards": [oversized_single],
    }

    # Reading/splitting saved legacy cards works even when the channel send switch is off.
    monkeypatch.setenv("DALTON_CAP_CHANNEL_FEISHU", "false")
    split_cards = report_tools._cards_to_submit(saved_stub)
    assert len(split_cards) >= 2
    split_sha = report_tools._official_hash(split_cards)
    assert split_sha is not None and split_sha != legacy_sha

    status_responses: list[dict[str, Any]] = [
        {
            "ok": True,
            "found": True,
            "profile": reports.PROFILE,
            "content_kind": "cards",
            "report_run_id": f"ai-finance:{DATE}",
            "content_sha256": legacy_sha,
            "status": "sent",
            "delivery_confirmed": True,
        },
        {
            "ok": True,
            "found": True,
            "profile": reports.PROFILE,
            "content_kind": "cards",
            "report_run_id": f"ai-finance:{DATE}",
            "content_sha256": split_sha,
            "status": "sent",
            "delivery_confirmed": True,
        },
    ]
    call_report_mock = create_autospec(
        report_tools._call_report,
        side_effect=lambda **_kwargs: status_responses.pop(0),
    )
    monkeypatch.setattr(report_tools, "_call_report", call_report_mock)

    unmatched = json.loads(await report_tools._finish("status", _config(), saved_stub))
    assert unmatched["ok"] is True
    assert unmatched["delivery_confirmed"] is False
    assert unmatched["code"] == "report_unconfirmed"
    assert unmatched["status"] == "sent"
    assert unmatched["content_sha256"] == legacy_sha

    confirmed = json.loads(await report_tools._finish("status", _config(), saved_stub))
    assert confirmed["ok"] is True
    assert confirmed["delivery_confirmed"] is True
    assert confirmed["code"] == "seen_pending"
    assert confirmed["status"] == "sent"
    assert confirmed["content_sha256"] == legacy_sha
    assert call_report_mock.await_count == 2

    # Sender split failure surfaces the sender's error code without touching delivery.
    failing_sender = create_autospec(FeishuCardSender, instance=True)
    failing_sender.fits_one_message.return_value = False
    failing_sender.split_card.return_value = ([], "card_limit_exceeded")
    monkeypatch.setattr(
        report_tools,
        "report_card_sender",
        create_autospec(report_card_sender, return_value=failing_sender),
    )
    split_failed = json.loads(await report_tools._finish("status", _config(), saved_stub))
    assert split_failed["ok"] is False
    assert split_failed["delivery_confirmed"] is False
    assert split_failed["code"] == "card_limit_exceeded"
    assert "status" not in split_failed
    assert call_report_mock.await_count == 2

    # Missing report card sender is handled the same way as an unsplittable card.
    monkeypatch.setattr(
        report_tools,
        "report_card_sender",
        create_autospec(report_card_sender, return_value=None),
    )
    no_sender = json.loads(await report_tools._finish("status", _config(), saved_stub))
    assert no_sender["ok"] is False
    assert no_sender["delivery_confirmed"] is False
    assert no_sender["code"] == "card_limit_exceeded"
    assert "status" not in no_sender
    assert call_report_mock.await_count == 2


def test_ai_finance_mixed_batch_sends_every_card_through_the_splitter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A batch with one oversized card splits every card in order, small ones included (same bytes as before the channel move)."""
    from src.dalton.data_jobs.notification_payloads import split_feishu_card_to_chunks

    filler = "\n".join(
        f"{idx}. 补充跟踪条目：AI 金融大模型推理成本下降、云厂资本开支上行与风控系统改造分析详情。"
        for idx in range(1, 280)
    )
    oversized_md = MARKDOWN.replace(
        "### 来源说明", "#### 补充产业细节（折叠）\n" + filler + "\n\n### 来源说明"
    )
    small = reports.render_daily_card(MARKDOWN, DATE)
    big = reports.render_daily_card(oversized_md, DATE)
    saved = {"batch_id": DATE, "card": small, "cards": [small, big]}

    sender = report_tools.report_card_sender()
    assert sender is not None
    spy = create_autospec(type(sender).split_card, side_effect=type(sender).split_card)
    monkeypatch.setattr(type(sender), "split_card", spy)

    got = report_tools._cards_to_submit(saved)

    assert [call.args[1] for call in spy.call_args_list] == [small, big]

    expected = [*split_feishu_card_to_chunks(small), *split_feishu_card_to_chunks(big)]
    assert report_tools._official_hash(got) == report_tools._official_hash(expected)
    assert len(got) >= 3
