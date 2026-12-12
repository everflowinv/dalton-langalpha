"""OC-1 ToB industry weekly: collect facts, then submit Feishu cards."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import create_autospec

import pytest
import yaml

from src.dalton.database.automation_reports import (
    REPORT_PROFILES,
    prepare_automation_report_content,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
SKILLS = REPO_ROOT / "plugins" / "dalton" / "skills"
SKILL_NAME = "dalton-tob-industry-weekly"
PROFILE = "tob-industry-weekly"
BANNED = (
    "discord",
    "feishu_send_card",
    ".openclaw",
    "openclaw_workspace",
    "xreach",
    "chat_id",
)
_RECIPIENT_OC_RE = re.compile(r"(?<![A-Za-z])oc_")
_TEXT_SUFFIXES = {".py", ".md", ".yaml", ".yml", ".json", ".txt"}
CARD = """# 💼 China & Global ToB Tracker — 2026-11-13

## 🎯 本周要点

- 本周 1 家发业绩，用友网络营收同比增加 12% 符合市场共识

## 口径说明

业绩窗口 11-06 至 11-13 ｜ 信源窗口 11-06 至 11-15 ｜ 事件驱动，覆盖 A/HK/US 120 家

## 🇨🇳 A股/港股业绩

- 本周 1 家发业绩，inline 1 家。

## 🇺🇸 美股软件业绩

- 本周无美股软件池内公司发业绩

## 🏢 信息服务与IT咨询

- 本周无信息服务池内公司发业绩

### 用友网络 · 金融IT ｜ 营收符合市场共识（折叠）

- 业绩：Q3 营收同比增加 12%，符合市场共识
- 指引：管理层维持全年指引区间
- 来源：公司三季报，2026-11-13

## 🎙 管理层重点发言（折叠）

本周无新增管理层重点发言

## 📈 卖方点评与预测修正（折叠）

本周无显著预测修正信号

## 👀 下周预告（折叠）

下周无池内重点公司发业绩
"""
OFF_SEASON_CARD = """# 💼 China & Global ToB Tracker — 2026-11-13

## 🎯 本周要点

- 本周财报淡季，无池内公司发业绩

## 口径说明

业绩窗口 11-06 至 11-13 ｜ 信源窗口 11-06 至 11-15 ｜ 事件驱动，覆盖 A/HK/US 120 家

## 👀 下周预告（折叠）

下周无池内重点公司发业绩
"""
REPORT = CARD.replace("## 🎯 本周要点", "## 本周总览") + "\n## 信源\n公司披露\n## 口径\n文本口径\n## 免责\n内部研究参考\n"
CONFIRM = ["--content-kind", "cards", "--delivery-confirmed", "--status", "sent"]
FRIDAY = "2026-11-13"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _cli():
    return _load(
        "tob_industry_weekly_agentturn",
        SKILLS / SKILL_NAME / "scripts" / "tob_industry_weekly.py",
    )


def _cninfo():
    return _load(
        "cninfo_a_scan_agentturn",
        SKILLS / SKILL_NAME / "scripts" / "cninfo_a_scan.py",
    )


def _run(module, argv: list[str]) -> tuple[int, dict]:
    buffer = StringIO()
    with redirect_stdout(buffer):
        code = module.main(argv)
    text = buffer.getvalue()
    return code, json.loads(text) if text.strip() else {}


def _run_captured(module, argv: list[str]) -> tuple[int, dict, str]:
    stdout = StringIO()
    stderr = StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = module.main(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
    text = stdout.getvalue()
    try:
        payload = json.loads(text) if text.strip() else {}
    except json.JSONDecodeError:
        payload = {"raw": text}
    return code, payload, stderr.getvalue()


def _bash_commands(text: str) -> list[list[str]]:
    commands: list[list[str]] = []
    for block in re.findall(r"```bash\n(.*?)```", text, re.DOTALL):
        tokens: list[str] = []
        for line in block.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped.endswith("\\"):
                stripped = stripped[:-1].strip()
            tokens.extend(stripped.split())
        current: list[str] = []
        for token in tokens:
            if token == "python3" and current:
                commands.append(current)
                current = [token]
            else:
                current.append(token)
        if current:
            commands.append(current)
    return commands


def _documented(subcommand: str, replacements: dict[str, str]) -> list[tuple[str, list[str]]]:
    text = (SKILLS / SKILL_NAME / "SKILL.md").read_text(encoding="utf-8")
    found: list[tuple[str, list[str]]] = []
    for command in _bash_commands(text):
        if subcommand not in command:
            continue
        script_at = next(index for index, token in enumerate(command) if token.endswith(".py"))
        argv: list[str] = []
        for token in command[script_at + 1 :]:
            token = token.strip("'\"")
            for old, new in replacements.items():
                token = token.replace(old, new)
            argv.append(token)
        found.append((command[script_at], argv))
    if not found:
        raise AssertionError(f"{SKILL_NAME} has no {subcommand} command")
    return found


def _note(workspace: Path, *extra: str) -> list[str]:
    return [
        "--json", "add-note", "--workspace-dir", str(workspace),
        "--ticker", "MSFT", "--company", "微软", "--market", "US",
        "--event-type", "earnings", "--direction", "beat",
        "--source-type", "company_disclosure",
        *extra,
    ]


def test_skill_frontmatter_and_registry() -> None:
    from harness.agent.middleware.skills.dalton_registry import (
        _DALTON_SKILL_SPECS,
        DALTON_SKILL_DEFINITIONS,
    )

    text = (SKILLS / SKILL_NAME / "SKILL.md").read_text(encoding="utf-8")
    assert text.startswith("---\n")
    end = text.find("\n---\n", 4)
    meta = yaml.safe_load(text[4:end])
    assert set(meta) == {"name", "description", "report_profiles", "report_profile_labels", "report_radar", "depends_on_skills", "requires_capabilities", "release"}
    assert meta["name"] == SKILL_NAME
    assert "触发词" not in meta["description"]
    assert len(meta["description"]) <= 120
    assert (SKILL_NAME, None, ("dalton-bullbear-tracker",)) in _DALTON_SKILL_SPECS
    assert DALTON_SKILL_DEFINITIONS[SKILL_NAME].requires == ("dalton-bullbear-tracker",)
    assert DALTON_SKILL_DEFINITIONS[SKILL_NAME].command is None
    assert DALTON_SKILL_DEFINITIONS[SKILL_NAME].description == meta["description"].strip()
    assert PROFILE in REPORT_PROFILES
    assert "--since <source-start>" in text
    assert "周一到周四写入的记录也要进正文" in text
    assert "started_at" in text
    assert "历史状态由主助手预先导入" in text
    assert "failure_targets" in text


def test_skill_tree_omits_delivery_targets() -> None:
    root = SKILLS / SKILL_NAME
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix not in _TEXT_SUFFIXES:
            continue
        if "__pycache__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        assert _RECIPIENT_OC_RE.search(text) is None, path
        for token in BANNED:
            assert token not in text, f"{path} contains {token}"


def test_documented_commands_run_offline(tmp_path: Path) -> None:
    cli = _cli()
    workspace = tmp_path / "tob"
    workspace.mkdir()
    replacements = {
        "<workspace>": str(workspace),
        "<as-of>": "2026-11-15",
        "<friday>": FRIDAY,
        "<source-start>": "2026-11-06",
    }
    self_tests = _documented("self-test", replacements)
    assert self_tests[0][0].endswith("tob_industry_weekly.py")
    assert self_tests[1][0].endswith("cninfo_a_scan.py")
    self_argv = self_tests[0][1]
    assert self_argv[:4] == ["--json", "self-test", "--workspace-dir", str(workspace)]
    assert "--network" in self_argv
    code, payload, err = _run_captured(cli, [arg for arg in self_argv if arg != "--network"])
    assert code == 0 and payload["ok"] is True, f"stderr={err!r} payload={payload!r}"
    code, payload, err = _run_captured(_cninfo(), self_tests[1][1])
    assert code == 0 and payload["ok"] is True, f"stderr={err!r} payload={payload!r}"

    anchor_argv = _documented("anchor", replacements)[0][1]
    assert anchor_argv[:4] == ["--json", "anchor", "--workspace-dir", str(workspace)]
    code, payload = _run(cli, anchor_argv)
    assert code == 0 and payload["friday"] == FRIDAY
    assert payload["report_run_id"] == f"{PROFILE}-{FRIDAY}"
    code, thursday = _run(
        cli,
        ["--json", "anchor", "--workspace-dir", str(workspace), "--as-of", "2026-11-12"],
    )
    assert code == 0 and thursday["friday"] == "2026-11-06"
    assert thursday["report_run_id"] == f"{PROFILE}-2026-11-06"

    card = workspace / "temp" / PROFILE / f"{FRIDAY}-card.md"
    card.parent.mkdir(parents=True)
    card.write_text(CARD, encoding="utf-8")
    (card.parent / f"{FRIDAY}.md").write_text(REPORT, encoding="utf-8")
    validates = _documented("validate", replacements)
    assert len(validates) == 1
    assert validates[0][1][:4] == ["--json", "validate", "--workspace-dir", str(workspace)]
    assert validates[0][1][validates[0][1].index("--profile") + 1] == "report"
    code, payload = _run(cli, validates[0][1])
    assert code == 0 and payload["ok"] is True, payload
    render_argv = _documented("render-card", replacements)[0][1]
    assert "--validate" in render_argv
    code, payload = _run(cli, render_argv)
    assert code == 0 and payload["ok"] is True, payload

    started_argv = _documented("start-collection", replacements)[0][1]
    assert started_argv[:4] == ["--json", "start-collection", "--workspace-dir", str(workspace)]
    code, started = _run(cli, started_argv)
    assert code == 0 and started["ok"] is True and started["kept"] is False, started
    recorded_argv = _documented("record-collection", replacements)[0][1]
    code, recorded = _run(cli, recorded_argv)
    assert code == 0 and recorded["ok"] is True and recorded["mode"] == "collect"
    assert recorded["started_at"] == started["started_at"]
    assert recorded["finished_at"]
    run_file = workspace / "state" / PROFILE / "collection-runs" / f"{FRIDAY}.json"
    assert run_file.is_file()
    assert "recorded_at" not in json.loads(run_file.read_text(encoding="utf-8"))
    assert not (workspace / "state" / PROFILE / "snapshots").exists()


def test_archive_and_snapshot_wait_for_delivery(tmp_path: Path) -> None:
    cli = _cli()
    workspace = tmp_path / "tob"
    workspace.mkdir()
    source = workspace / "temp" / PROFILE / f"{FRIDAY}.md"
    source.parent.mkdir(parents=True)
    source.write_text(REPORT, encoding="utf-8")
    code, refused = _run(
        cli,
        [
            "--json", "archive", "--workspace-dir", str(workspace),
            "--file", f"temp/{PROFILE}/{FRIDAY}.md", "--as-of", FRIDAY,
        ],
    )
    assert code == 1 and refused["error"] == "未确认发送" and refused["written"] is None
    code, refused_text = _run(
        cli,
        [
            "--json", "archive", "--workspace-dir", str(workspace),
            "--file", f"temp/{PROFILE}/{FRIDAY}.md", "--as-of", FRIDAY,
            "--content-kind", "text", "--delivery-confirmed", "--status", "sent",
        ],
    )
    assert code == 1 and refused_text["error"] == "未确认发送" and refused_text["written"] is None
    code, refused = _run(
        cli,
        ["--json", "snapshot", "--workspace-dir", str(workspace), "--as-of", FRIDAY, "--write"],
    )
    assert code == 1 and refused["error"] == "未确认发送" and refused["written"] is None
    assert not (workspace / "research-outputs").exists()
    assert not (workspace / "state" / PROFILE / "snapshots").exists()

    replacements = {
        "<workspace>": str(workspace),
        "<friday>": FRIDAY,
        "<as-of>": FRIDAY,
    }
    code, archived = _run(cli, _documented("archive", replacements)[0][1])
    assert code == 0
    assert archived["written"] == f"research-outputs/tob-industry-tracker/{FRIDAY}.md"
    assert not (workspace / "state" / PROFILE / "snapshots" / f"{FRIDAY}.json").exists()
    code, snap = _run(cli, _documented("snapshot", replacements)[0][1])
    assert code == 0
    assert snap["written"] == f"state/{PROFILE}/snapshots/{FRIDAY}.json"
    assert (workspace / snap["written"]).is_file()


def test_paths_do_not_escape_or_follow_symlinks(tmp_path: Path) -> None:
    cli = _cli()
    workspace = tmp_path / "tob"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    note = _note(
        workspace,
        "--evidence-grade", "A",
        "--claim", "营收同比增加",
        "--source-date", FRIDAY,
        "--week-of", FRIDAY,
    )
    os.symlink(outside, workspace / "state")
    with pytest.raises(ValueError, match="path must stay inside the workspace"):
        cli._card_io().workspace_file(workspace, f"state/{PROFILE}/notes.jsonl")
    code, payload = _run(cli, note)
    assert code == 1
    assert "path must stay inside the workspace" in payload["error"]
    assert list(outside.iterdir()) == []
    (workspace / "state").unlink()

    folder = workspace / "state" / PROFILE
    folder.mkdir(parents=True)
    sentinel = tmp_path / "sentinel.txt"
    sentinel.write_text("sentinel", encoding="utf-8")
    os.symlink(sentinel, folder / "notes.jsonl")
    code, payload = _run(cli, note)
    assert code == 1 and "refusing symlink" in payload["error"]
    assert sentinel.read_text(encoding="utf-8") == "sentinel"

    code, escaped = _run(
        cli,
        [
            "--json", "archive", "--workspace-dir", str(workspace),
            "--file", "../secret.md", "--as-of", FRIDAY, *CONFIRM,
        ],
    )
    assert code == 1 and "path must stay inside the workspace" in escaped["error"]
    assert not (tmp_path / "secret.md").exists()

    linked = tmp_path / "linked-workspace"
    os.symlink(workspace, linked)
    code, payload = _run(cli, ["--json", "anchor", "--workspace-dir", str(linked)])
    assert code == 1 and "symlink" in payload["error"]


def test_network_probe_uses_autospec(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cli = _cli()
    source = Path(cli.__file__).read_text(encoding="utf-8")
    assert "import socket" not in source
    assert "urllib" not in source
    probe = create_autospec(cli._network_probe, return_value={"detail": "offline"})
    monkeypatch.setattr(cli, "_network_probe", probe)
    workspace = tmp_path / "tob"
    workspace.mkdir()
    code, payload = _run(
        cli, ["--json", "self-test", "--workspace-dir", str(workspace)]
    )
    assert code == 0 and payload["ok"] is True, payload
    assert probe.call_count == 0
    code, payload = _run(
        cli, ["--json", "self-test", "--workspace-dir", str(workspace), "--network"]
    )
    assert code == 0 and payload["ok"] is True, payload
    probe.assert_called_once_with()


def test_screen_uses_utc8_and_closed_interval(tmp_path: Path) -> None:
    cninfo = _cninfo()
    assert cninfo.cn_date(1786671000000) == "2026-08-14"
    checks = {item["check"]: item for item in cninfo.offline_checks()}
    assert checks["cn_date_utc8"]["ok"] is True
    assert checks["sedate_closed_interval"]["ok"] is True
    assert checks["universe_a_shares"]["ok"] is True

    workspace = tmp_path / "tob"
    filings = workspace / "state" / PROFILE / "a-filings.json"
    filings.parent.mkdir(parents=True)
    companies = {
        row["ticker"].split(".")[0]: [{"ok": True, "rows": []}]
        for row in cninfo.a_share_rows()
    }
    companies["600588"] = [
        {
            "ok": True,
            "rows": [
                {
                    "ticker": "600588",
                    "title": "2026年半年度报告",
                    "announcementTime": 1786671000000,
                    "adjunctUrl": "finalpage/demo.pdf",
                },
                {
                    "ticker": "600588",
                    "title": "2026年半年度报告",
                    "date": "2026-08-15",
                },
                {
                    "ticker": "600588",
                    "title": "2026年半年度报告摘要",
                    "date": "2026-08-14",
                },
            ],
        }
    ]
    filings.write_text(json.dumps({"companies": companies}), encoding="utf-8")
    argv = _documented(
        "screen",
        {
            "<workspace>": str(workspace),
            "<source-start>": "2026-08-14",
            "<friday>": "2026-08-14",
        },
    )[0][1]
    assert argv[:4] == ["--json", "screen", "--workspace-dir", str(workspace)]
    code, payload = _run(cninfo, argv)
    assert code == 0 and payload["ok"] is True, payload
    assert payload["incomplete"] is False
    assert payload["scanned"] == 56
    assert payload["errors"] == [] and payload["missing"] == []
    assert payload["closed_interval"] is True
    hits = payload["companies"]["600588.SH"]["hits"]
    assert payload["hit_companies"] == 1 and len(hits) == 1
    assert hits[0]["date"] == "2026-08-14"
    assert payload["dropped_outside_window"] == 1
    assert (workspace / "state" / PROFILE / "a-scan.json").is_file()


def test_screen_merges_calls_and_rejects_bad_shapes(tmp_path: Path) -> None:
    cninfo = _cninfo()
    pool = [row["ticker"] for row in cninfo.a_share_rows()]
    merged = "600588.SH"
    mixed = next(ticker for ticker in pool if ticker != merged)
    false_only = next(ticker for ticker in pool if ticker not in {merged, mixed})
    empty = next(ticker for ticker in pool if ticker not in {merged, mixed, false_only})
    same = {
        "title": "2026年半年度报告",
        "date": "2026-08-14",
        "url": "http://static.cninfo.com.cn/finalpage/a.pdf",
    }
    companies = {
        ticker.split(".")[0]: [{"ok": True, "rows": []}]
        for ticker in pool
        if ticker not in {mixed, false_only, empty}
    }
    companies["600588"] = [
        {
            "ok": True,
            "rows": [
                same,
                {"title": "2026年半年度报告", "date": "2026-08-15", "url": "http://static.cninfo.com.cn/b.pdf"},
            ],
        },
        {
            "ok": True,
            "data": [
                same,
                {"title": "2026年第三季度报告", "date": "2026-08-14", "url": "http://static.cninfo.com.cn/c.pdf"},
            ],
        },
    ]
    companies[mixed.split(".")[0]] = [
        {"ok": True, "rows": [{"title": "2026年半年度报告", "date": "2026-08-14", "url": "http://x/a"}]},
        {"ok": False, "error": "timeout"},
    ]
    companies[false_only.split(".")[0]] = [{"ok": False}]
    companies[empty.split(".")[0]] = []
    workspace = tmp_path / "tob"
    filings = workspace / "state" / PROFILE / "a-filings.json"
    filings.parent.mkdir(parents=True)
    filings.write_text(json.dumps({"companies": companies}), encoding="utf-8")
    argv = _documented(
        "screen",
        {
            "<workspace>": str(workspace),
            "<source-start>": "2026-08-14",
            "<friday>": "2026-08-14",
        },
    )[0][1]
    code, payload = _run(cninfo, argv)
    assert code == 0 and payload["ok"] is False, payload
    assert payload["incomplete"] is True
    hits = payload["companies"]["600588.SH"]["hits"]
    assert {item["title"] for item in hits} == {"2026年半年度报告", "2026年第三季度报告"}
    assert len(hits) == 2
    assert payload["dropped_outside_window"] == 1
    assert payload["errors"] == sorted([mixed, false_only])
    assert payload["error_details"][mixed] == "timeout"
    assert payload["error_details"][false_only] == "ok 不是 true"
    assert payload["companies"].get(mixed, {}).get("hits", []) == []
    assert payload["missing"] == [empty]
    assert payload["scanned"] == 53

    listed = cninfo.screen_rows([{"ok": False}], "2026-08-14", "2026-08-14")
    assert listed["ok"] is False and "格式" in listed["error"]
    assert listed["errors"] == [] and listed["missing"] == []
    assert listed["scanned"] == 0


def test_plan_windows_and_notes_since(tmp_path: Path) -> None:
    cli = _cli()
    workspace = tmp_path / "tob"
    workspace.mkdir()
    replacements = {
        "<workspace>": str(workspace),
        "<friday>": FRIDAY,
        "<as-of>": FRIDAY,
        "<source-start>": "2026-11-06",
        "<a-date>": "2026-11-12",
        "<hk-date>": "2026-11-12",
        "<us-date>": "2026-11-12",
    }
    state = workspace / "state" / PROFILE
    state.mkdir(parents=True)
    (state / "sessions.json").write_text(
        json.dumps({
            "weeks": {
                FRIDAY: {"markets": {"A": "2026-11-04", "HK": "2026-11-04", "US": "2026-11-04"}},
            },
        }),
        encoding="utf-8",
    )
    code, plan = _run(cli, _documented("plan", replacements)[0][1])
    assert code == 0 and plan["ok"] is True, plan
    assert "window" not in plan
    assert plan["price_window"] is None
    assert plan["price_window_missing"] is True
    assert plan["price_as_of"] is None
    assert plan["source_window"]["start"] == "2026-11-06"
    assert plan["source_window"]["end_at"].endswith("+08:00")
    assert "2026-11-04" in plan["holiday_note"]
    assert "2026-11-06" in plan["holiday_note"]
    assert "本期不输出业绩窗口" in plan["holiday_note"]
    assert plan["missing_count"] == 0

    code, perf = _run(cli, _documented("perf", replacements)[0][1])
    assert code == 0 and perf["ok"] is True, perf
    assert perf["requested_as_of"] == FRIDAY
    assert perf["price_as_of"] is None
    assert perf["as_of"] == FRIDAY
    assert perf["price_window"] is None
    assert "本期不输出业绩窗口" in perf["holiday_note"]

    (state / "sessions.json").write_text(
        json.dumps({
            "markets": {"A": "2026-11-01", "HK": "2026-11-01", "US": "2026-11-01"},
            "weeks": {
                "2026-11-06": {
                    "markets": {"A": "2026-11-06", "HK": "2026-11-06", "US": "2026-11-06"},
                },
            },
        }),
        encoding="utf-8",
    )
    code, partial = _run(
        cli,
        [
            "--json", "record-sessions", "--workspace-dir", str(workspace),
            "--as-of", FRIDAY, "--a-date", "2026-11-12",
        ],
    )
    assert code == 0 and partial["markets"] == {"A": "2026-11-12"}, partial
    stored = json.loads((state / "sessions.json").read_text(encoding="utf-8"))
    assert "markets" not in stored
    assert stored["weeks"]["2026-11-06"]["markets"]["HK"] == "2026-11-06"
    assert stored["weeks"][FRIDAY]["markets"] == {"A": "2026-11-12"}
    code, plan = _run(cli, _documented("plan", replacements)[0][1])
    assert plan["missing_count"] == 2
    assert plan["missing_markets"] == ["HK", "US"]
    assert plan["price_as_of"] is None
    assert plan["price_window"]["end"] == FRIDAY
    assert plan["price_window_missing"] is False

    code, aligned = _run(cli, _documented("record-sessions", replacements)[0][1])
    assert code == 0 and aligned["markets"]["US"] == "2026-11-12", aligned
    code, plan = _run(cli, _documented("plan", replacements)[0][1])
    assert plan["price_window"]["start"] == "2026-11-06"
    assert plan["price_window"]["end"] == "2026-11-12"
    assert plan["price_as_of"] == "2026-11-12"
    assert plan["price_window_missing"] is False
    assert plan["missing_count"] == 0
    assert plan["holiday_note"]
    assert "本期不输出业绩窗口" not in plan["holiday_note"]
    code, perf = _run(cli, _documented("perf", replacements)[0][1])
    assert perf["price_as_of"] == "2026-11-12"
    assert perf["as_of"] == perf["price_as_of"]

    samples = [
        ("2026-11-01", "2026-11-13", "周次入窗"),
        ("2026-11-10", "2026-11-01", "来源入窗"),
        ("2026-11-01", "2026-11-01", "窗口外"),
        ("2026-11-06", "2026-11-06", "上周五入窗"),
        ("2026-11-05", "2026-10-30", "上周五前"),
    ]
    for source_date, week_of, claim in samples:
        code, added = _run(
            cli,
            _note(
                workspace,
                "--evidence-grade", "A",
                "--claim", claim,
                "--source-date", source_date,
                "--week-of", week_of,
            ),
        )
        assert code == 0 and added["ok"] is True, added
    code, listed = _run(cli, _documented("notes", replacements)[0][1])
    assert code == 0 and listed["count"] == 3
    assert {row["claim"] for row in listed["notes"]} == {"周次入窗", "来源入窗", "上周五入窗"}


def test_collection_keeps_earliest_start(tmp_path: Path) -> None:
    cli = _cli()
    workspace = tmp_path / "tob"
    workspace.mkdir()
    replacements = {"<workspace>": str(workspace), "<friday>": FRIDAY}
    finish = _documented("record-collection", replacements)[0][1]
    code, missing = _run(cli, finish)
    assert code == 1 and "start-collection" in missing["hint"]
    start = _documented("start-collection", replacements)[0][1]
    code, first = _run(cli, start)
    assert code == 0 and first["kept"] is False, first
    run_file = workspace / "state" / PROFILE / "collection-runs" / f"{FRIDAY}.json"
    body = json.loads(run_file.read_text(encoding="utf-8"))
    body["started_at"] = "2026-11-13T14:00:00+08:00"
    run_file.write_text(json.dumps(body), encoding="utf-8")
    code, again = _run(cli, start)
    assert code == 0 and again["kept"] is True, again
    assert again["started_at"] == "2026-11-13T14:00:00+08:00"
    code, done = _run(cli, finish)
    assert code == 0 and done["started_at"] == "2026-11-13T14:00:00+08:00", done
    assert done["finished_at"]
    saved = json.loads(run_file.read_text(encoding="utf-8"))
    assert saved["started_at"] == "2026-11-13T14:00:00+08:00"
    assert saved["finished_at"] == done["finished_at"]
    assert "recorded_at" not in saved


def test_notes_reject_weak_evidence_and_card_length(tmp_path: Path) -> None:
    cli = _cli()
    workspace = tmp_path / "tob"
    workspace.mkdir()
    code, rejected = _run(
        cli,
        _note(
            workspace,
            "--evidence-grade", "D",
            "--claim", "转述",
            "--source-date", FRIDAY,
        ),
    )
    assert code == 1 and "D 级" in rejected["error"]
    code, rejected = _run(
        cli,
        _note(
            workspace,
            "--evidence-grade", "B",
            "--claim", "口头数字",
            "--source-date", FRIDAY,
        ),
    )
    assert code == 1 and "cross-check" in rejected["error"]
    code, rejected = _run(
        cli,
        _note(
            workspace,
            "--evidence-grade", "A",
            "--claim", "逐字过长",
            "--source-date", FRIDAY,
            "--verbatim", " ".join(["alpha"] * 21),
        ),
    )
    assert code == 1 and "20" in rejected["error"]
    code, rejected = _run(
        cli,
        [
            "--json", "add-note", "--workspace-dir", str(workspace),
            "--ticker", "MSFT", "--company", "微软", "--market", "US",
            "--event-type", "management", "--evidence-grade", "A",
            "--direction", "neutral", "--source-type", "earnings_call",
            "--claim", "云需求放缓", "--source-date", FRIDAY,
        ],
    )
    assert code == 1 and "source-attribution" in rejected["error"]

    long_rel = f"temp/{PROFILE}/long-card.md"
    long_path = workspace / long_rel
    long_path.parent.mkdir(parents=True)
    long_path.write_text(CARD + ("甲" * 10001), encoding="utf-8")
    code, payload = _run(
        cli,
        [
            "--json", "validate", "--workspace-dir", str(workspace),
            "--file", long_rel, "--profile", "card",
        ],
    )
    assert code == 0 and payload["ok"] is False
    assert any(item["type"] == "card_too_long" for item in payload["problems"])


def test_call_rows_read_the_probe_envelopes() -> None:
    cninfo = _cninfo()
    row = {"title": "2026年半年度报告", "date": "2026-08-14", "url": "http://x/a"}
    for call in (
        {"ok": True, "filings": [row]},
        {"ok": True, "items": [row]},
        {"ok": True, "results": [row]},
        {"ok": True, "data": {"rows": [row]}},
        {"ok": True, "data": {"filings": [row]}},
    ):
        assert cninfo._call_rows(call) == [row], call
        assert cninfo._call_failure(call) is None, call
    assert cninfo._call_failure({"ok": True, "data": {"ok": False, "error": "upstream down"}}) == "upstream down"
    assert cninfo._call_failure({"ok": True, "data": {"isError": True}}) == "data.ok 是 false"


def test_tob_render_card_schema_2_shared_builder(tmp_path: Path) -> None:
    cli = _cli()
    shared_renderer = (SKILLS / "dalton-bullbear-tracker" / "scripts" / "render_card.py").resolve()
    io_mod = cli._card_io()
    assert io_mod.find_renderer().resolve() == shared_renderer
    loaded_renderer = io_mod.load_renderer_module()
    assert Path(loaded_renderer.__file__).resolve() == shared_renderer
    assert callable(getattr(loaded_renderer, "markdown_to_card_elements", None))

    workspace = tmp_path / "tob"
    workspace.mkdir()
    card_rel = f"temp/{PROFILE}/{FRIDAY}-card.md"
    out_rel = f"temp/{PROFILE}/{FRIDAY}-card.json"
    card_path = workspace / card_rel
    card_path.parent.mkdir(parents=True)
    card_path.write_text(CARD, encoding="utf-8")

    render_argv = _documented(
        "render-card",
        {"<workspace>": str(workspace), "<friday>": FRIDAY},
    )[0][1]
    assert render_argv[:4] == ["--json", "render-card", "--workspace-dir", str(workspace)]
    code, payload = _run(cli, render_argv)
    assert code == 0 and payload["ok"] is True, payload
    assert payload["path"] == out_rel
    assert (workspace / out_rel).is_file()

    card = payload["card"]
    assert payload["cards"] == [card]
    assert json.loads((workspace / out_rel).read_text(encoding="utf-8")) == payload["cards"]
    assert card["schema"] == "2.0"
    assert card["header"]["template"] == "blue"
    assert FRIDAY in card["header"]["title"]["content"]
    assert card["header"]["text_tag_list"][0]["text"]["content"] == "周度 Tracking"

    elements = card["body"]["elements"]
    assert elements[0]["tag"] == "markdown"
    assert "本周要点" in elements[0]["content"]
    notation = [el for el in elements if el.get("text_size") == "notation"]
    assert notation and "口径说明" in notation[0]["content"]
    panels = [el for el in elements if el.get("tag") == "collapsible_panel"]
    panel_titles = [panel["header"]["title"]["content"] for panel in panels]
    assert len(panels) >= 4
    assert any("用友网络" in title for title in panel_titles)
    assert all(panel.get("expanded") is False for panel in panels)

    prepared, err = prepare_automation_report_content(
        profile=PROFILE,
        cards=payload["cards"],
        failure_text=None,
    )
    assert err is None and prepared is not None and prepared["content_kind"] == "cards"

    reused_code, reused_payload = _run(cli, render_argv)
    assert reused_code == 0 and reused_payload["reused"] is True

    regen_code, regen = _run(
        cli,
        [
            "--json", "render-card", "--workspace-dir", str(workspace),
            "--file", card_rel, "--output", out_rel, "--title", "修订后的标题",
        ],
    )
    assert regen_code == 0 and regen["ok"] is True and regen["reused"] is False
    assert regen["card"]["header"]["title"]["content"] == "修订后的标题"
    assert json.loads((workspace / out_rel).read_text(encoding="utf-8")) == regen["cards"]

    protected_rel = f"research-outputs/tob-industry-tracker/{FRIDAY}.md"
    protected_path = workspace / protected_rel
    protected_path.parent.mkdir(parents=True, exist_ok=True)
    protected_path.write_text("# 已有归档正文\n", encoding="utf-8")
    conflict_code, conflict = _run(
        cli,
        [
            "--json", "render-card", "--workspace-dir", str(workspace),
            "--file", card_rel, "--output", protected_rel,
        ],
    )
    assert conflict_code == 1 and conflict["error"] == "card_conflict"
    assert protected_path.read_text(encoding="utf-8") == "# 已有归档正文\n"

    off_rel = f"temp/{PROFILE}/off-season-card.md"
    off_out = f"temp/{PROFILE}/off-season-card.json"
    (workspace / off_rel).write_text(OFF_SEASON_CARD, encoding="utf-8")
    off_code, off_payload = _run(
        cli,
        [
            "--json", "render-card", "--workspace-dir", str(workspace), "--validate",
            "--file", off_rel, "--output", off_out,
        ],
    )
    assert off_code == 0 and off_payload["ok"] is True, off_payload
    assert json.loads((workspace / off_out).read_text(encoding="utf-8")) == off_payload["cards"]

    missing_rel = f"temp/{PROFILE}/missing-caliber-card.md"
    missing_out = f"temp/{PROFILE}/missing-caliber-card.json"
    (workspace / missing_rel).write_text(
        CARD.replace("## 口径说明", "## 补充说明\n\n口径说明见归档"),
        encoding="utf-8",
    )
    nc_code, nc_payload = _run(
        cli,
        [
            "--json", "render-card", "--workspace-dir", str(workspace), "--validate",
            "--file", missing_rel, "--output", missing_out,
        ],
    )
    assert nc_code == 1 and nc_payload["ok"] is False
    assert any(
        item["type"] == "missing_section" and "口径说明" in item["detail"]
        for item in nc_payload["problems"]
    )
    assert not (workspace / missing_out).exists()

    latex_rel = f"temp/{PROFILE}/latex-card.md"
    latex_out = f"temp/{PROFILE}/latex-card.json"
    (workspace / latex_rel).write_text(CARD + "\n营收 $100$ 亿美元\n", encoding="utf-8")
    code, bad = _run(
        cli,
        [
            "--json", "render-card", "--workspace-dir", str(workspace), "--validate",
            "--file", latex_rel, "--output", latex_out,
        ],
    )
    assert code == 1 and bad["ok"] is False
    assert any(item["type"] == "feishu_latex_risk" for item in bad["problems"])
    assert not (workspace / latex_out).exists()

    long_rel = f"temp/{PROFILE}/long-render-card.md"
    long_out = f"temp/{PROFILE}/long-render-card.json"
    (workspace / long_rel).write_text(CARD + ("甲" * 10001), encoding="utf-8")
    code, too_long = _run(
        cli,
        [
            "--json", "render-card", "--workspace-dir", str(workspace), "--validate",
            "--file", long_rel, "--output", long_out,
        ],
    )
    assert code == 1 and too_long["ok"] is False
    assert any(item["type"] == "card_too_long" for item in too_long["problems"])
    assert not (workspace / long_out).exists()

    active_missing_rel = f"temp/{PROFILE}/active-missing-mgmt.md"
    active_missing_out = f"temp/{PROFILE}/active-missing-mgmt.json"
    (workspace / active_missing_rel).write_text(
        OFF_SEASON_CARD.replace("本周财报淡季，无池内公司发业绩", "本周 1 家发业绩，营收符合市场共识"),
        encoding="utf-8",
    )
    am_code, am_payload = _run(
        cli,
        [
            "--json", "render-card", "--workspace-dir", str(workspace), "--validate",
            "--file", active_missing_rel, "--output", active_missing_out,
        ],
    )
    assert am_code == 1 and am_payload["ok"] is False
    assert any(
        item["type"] == "missing_section" and "管理层" in item["detail"]
        for item in am_payload["problems"]
    )
    assert not (workspace / active_missing_out).exists()

    chunk_rel = f"temp/{PROFILE}/multi-card.md"
    chunk_out = f"temp/{PROFILE}/multi-card.json"
    # Stay under CARD_MAX_CHARS (10,000 chars) while exceeding 30KB UTF-8 so render_card chunks into >=2 cards.
    company_blocks = "\n\n".join(
        f"### 公司{idx} · 企业软件 ｜ 营收符合市场共识（折叠）\n\n"
        + ("- 业绩：季度营收符合市场共识，管理层维持全年指引区间，详情见财报原文。\n" * 27)
        for idx in range(1, 10)
    )
    multi_md = CARD + "\n\n" + company_blocks + "\n"
    assert len(multi_md) <= cli.CARD_MAX_CHARS
    (workspace / chunk_rel).write_text(multi_md, encoding="utf-8")
    chunk_code, chunk_payload = _run(
        cli,
        [
            "--json", "render-card", "--workspace-dir", str(workspace), "--validate",
            "--file", chunk_rel, "--output", chunk_out,
        ],
    )
    assert chunk_code == 0 and chunk_payload["ok"] is True, chunk_payload
    assert chunk_payload["chunk_count"] >= 2
    assert len(chunk_payload["cards"]) == chunk_payload["chunk_count"]
    assert "card" not in chunk_payload
    saved_chunks = json.loads((workspace / chunk_out).read_text(encoding="utf-8"))
    assert isinstance(saved_chunks, list) and saved_chunks == chunk_payload["cards"]
    first_card_json = json.dumps(saved_chunks[0], ensure_ascii=False)
    for heading in ("A股/港股业绩", "美股软件业绩", "信息服务与IT咨询"):
        assert heading in first_card_json
    prepared_multi, err_multi = prepare_automation_report_content(
        profile=PROFILE,
        cards=saved_chunks,
        failure_text=None,
    )
    assert err_multi is None and prepared_multi is not None
    assert prepared_multi["content_kind"] == "cards"
    assert prepared_multi["expected_item_count"] == len(saved_chunks)

    tpl_rel = f"temp/{PROFILE}/template-card.md"
    tpl_out = f"temp/{PROFILE}/template-card.json"
    (workspace / tpl_rel).write_text(
        (SKILLS / SKILL_NAME / "templates" / "card.md").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    tpl_code, tpl_payload = _run(
        cli,
        [
            "--json", "render-card", "--workspace-dir", str(workspace),
            "--file", tpl_rel, "--output", tpl_out,
        ],
    )
    assert tpl_code == 0 and tpl_payload["ok"] is True, tpl_payload
    tpl_elements = tpl_payload["card"]["body"]["elements"]
    assert "本周要点" in tpl_elements[0]["content"]
    tpl_panels = [el for el in tpl_elements if el.get("tag") == "collapsible_panel"]
    assert any("用友网络" in p["header"]["title"]["content"] for p in tpl_panels)
