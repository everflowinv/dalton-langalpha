"""Tests for Step 2 (Round 3) of `wechat_mp` rollout: strictly last, optional, zero impact on original judgments."""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import create_autospec

import pytest

from src.dalton.capabilities import CapabilityId
from src.dalton.content_assembly import (
    assemble_js_text,
    assemble_markdown_text,
    assemble_text,
    decide_topic_research_internal_memory,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
EXTRA_PLUGINS_DIR = REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "extra_plugins"

TARGET_MARKDOWN_FILES: tuple[str, ...] = (
    "plugins/dalton/skills/dalton-topic-research/SKILL.md",
    "plugins/dalton/skills/dalton-topic-research/references/clusters-investment.md",
    "plugins/dalton/skills/dalton-bullbear/SKILL.md",
    "plugins/dalton/skills/dalton-bullbear/references/v42-structure.md",
    "plugins/dalton/skills/dalton-thesis-delta/SKILL.md",
    "plugins/dalton/skills/dalton-sector-delta/SKILL.md",
    "plugins/dalton/skills/dalton-bullbear-tracker/references/common-rules.md",
    "plugins/dalton/skills/dalton-earnings-preview/SKILL.md",
    "plugins/dalton/skills/dalton-earnings-preview/references/retrieval.md",
    "plugins/dalton/skills/dalton-earnings-preview/templates/preview.md",
    "plugins/dalton/skills/dalton-pm-qa/SKILL.md",
    "plugins/dalton/skills/dalton-weekly-review/references/core-five-sources.md",
    "plugins/dalton/skills/dalton-weekly-review/references/watch-rules.md",
)

TARGET_WORKFLOW_JS_FILES: tuple[str, ...] = (
    "workflows/topic-research/workflow.js",
    "workflows/bullbear-doc/workflow.js",
)


def _load_script_module(mod_name: str, rel_path: str) -> Any:
    path = REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _reset_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "APP_ENV",
        "DALTON_PROFILE",
        "DALTON_EXTRA_PLUGINS_DIR",
        "DALTON_RESEARCH_HOST_URL",
        "DALTON_RESEARCH_HOST_BASE_URL",
        "DALTON_PLUGIN_WECHAT_MP_ENABLED",
        "DALTON_RESEARCHDATA_URL",
        "PTC_WORKSPACE_CONFIG",
    ):
        monkeypatch.delenv(key, raising=False)


def _enable_wechat_mp_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _reset_env(monkeypatch)
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.setenv("DALTON_RESEARCH_HOST_URL", "http://127.0.0.1:8788")
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))
    monkeypatch.setenv("DALTON_PLUGIN_WECHAT_MP_ENABLED", "true")


def _write_mcp_cfg(tmp_path: Path, name: str, servers: dict[str, Any]) -> Path:
    cfg_path = tmp_path / name
    cfg_path.write_text(json.dumps({"servers": servers}), encoding="utf-8")
    return cfg_path


def _bridge_call_sig(
    tool_name: str, arguments: dict[str, Any], timeout: int = 120
) -> dict[str, Any]:
    return {"ok": True, "data": {}}


def _read_doc_sig(doc_id: str) -> dict[str, Any]:
    return {"ok": True, "text": "", "pages": 1, "error": None, "quota": False}


def _flagged_mcp_call_sig(server: str, tool: str, args: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    return ({}, False)


@pytest.mark.parametrize("rel_path", TARGET_MARKDOWN_FILES)
def test_markdown_skills_wechat_mp_capability_on_and_off(
    rel_path: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each skill/reference adds optional `dalton_wechat_mp` when enabled and omits it cleanly when off."""
    path = REPO_ROOT / rel_path
    raw = path.read_text(encoding="utf-8")
    everflow_caps = frozenset(CapabilityId) - {CapabilityId.TRANSCRIPTION}

    # 1. Capability ON
    _enable_wechat_mp_env(monkeypatch)
    rendered_on = assemble_markdown_text(
        raw,
        path=path,
        capabilities=everflow_caps,
        runtime_flags={"research_all": True},
    )
    assert (
        "dalton_wechat_mp" in rendered_on
        or "wechat-mp" in rendered_on
        or "wxmp:" in rendered_on
    ), f"{rel_path} missing wechat_mp mention when enabled"
    if not rel_path.endswith(("templates/preview.md", "dalton-bullbear-tracker/references/common-rules.md")):
        assert "evidence-and-sources.md" in rendered_on, (
            f"{rel_path} missing conventions reference when wechat_mp enabled"
        )
    assert "、、" not in rendered_on, f"{rel_path} has stray double punctuation"

    # 2. Capability OFF (explicitly disabled)
    monkeypatch.setenv("DALTON_PLUGIN_WECHAT_MP_ENABLED", "false")
    rendered_off = assemble_markdown_text(
        raw,
        path=path,
        capabilities=everflow_caps,
        runtime_flags={"research_all": True},
    )
    assert "dalton_wechat_mp" not in rendered_off
    assert "wechat-mp" not in rendered_off
    assert "wxmp:" not in rendered_off
    assert "公众号文章库" not in rendered_off
    assert "、、" not in rendered_off

    # 3. Core profile default (off)
    _reset_env(monkeypatch)
    monkeypatch.setenv("APP_ENV", "core")
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(EXTRA_PLUGINS_DIR))
    core_caps = frozenset({CapabilityId.COMPANY_WIKI})
    rendered_core = assemble_markdown_text(
        raw,
        path=path,
        capabilities=core_caps,
        runtime_flags={"research_all": False},
    )
    assert "dalton_wechat_mp" not in rendered_core
    assert "wechat-mp" not in rendered_core
    assert "wxmp:" not in rendered_core
    assert "公众号文章库" not in rendered_core


def test_only_wechat_mp_preserves_public_branches_and_does_not_enable_topic_internal_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When ONLY `wechat_mp` is enabled (no original internal libraries), public branches stay intact and topic-research does not require `internal-memory.md`."""
    _enable_wechat_mp_env(monkeypatch)
    no_internal_caps: frozenset[CapabilityId] = frozenset()

    # 1. 财报前瞻 SKILL.md: Step 2 / Step 3 / Step 8 keep public branches + standalone wechat_mp supplement
    ep_path = REPO_ROOT / "plugins/dalton/skills/dalton-earnings-preview/SKILL.md"
    ep_rendered = assemble_markdown_text(
        ep_path.read_text(encoding="utf-8"),
        path=ep_path,
        capabilities=no_internal_caps,
        runtime_flags={"research_all": False},
    )
    assert "通过 `WebSearch`、工作区历史笔记及公开市场/研究渠道" in ep_rendered
    assert "及公开机构评论**：可按需补充检索公众号文章库（`dalton_wechat_mp`）" in ep_rendered
    assert "公开研究渠道、工作区笔记与行业前瞻均已按公司名和 ticker 检索" in ep_rendered
    assert "dalton_wechat_mp" in ep_rendered

    # Even with all capabilities on, Step 8 checklist does NOT include dalton_wechat_mp as mandatory
    everflow_caps = frozenset(CapabilityId) - {CapabilityId.TRANSCRIPTION}
    ep_all = assemble_markdown_text(
        ep_path.read_text(encoding="utf-8"),
        path=ep_path,
        capabilities=everflow_caps,
        runtime_flags={"research_all": True},
    )
    checklist_line = next(line for line in ep_all.splitlines() if "已启用的内部研究入口" in line)
    assert "dalton_wechat_mp" not in checklist_line

    # 2. 选题研究 SKILL.md: keeps public industry reports branch and does NOT require internal-memory.md
    tr_path = REPO_ROOT / "plugins/dalton/skills/dalton-topic-research/SKILL.md"
    tr_rendered = assemble_markdown_text(
        tr_path.read_text(encoding="utf-8"),
        path=tr_path,
        capabilities=no_internal_caps,
        runtime_flags={"research_all": False},
    )
    assert "及权威行业研究报告（`WebSearch` / `web_fetch`）。可按需补充检索公众号文章库（`dalton_wechat_mp.search`）" in tr_rendered
    assert "公开一线访谈与社区情绪/线索层" in tr_rendered
    assert "internal-memory.md" not in tr_rendered

    # 3. 选题研究 workflow.js: ONLY wechat_mp does NOT emit internal-memory branch or mandatory deliverable
    tr_wf_path = REPO_ROOT / "workflows/topic-research/workflow.js"
    tr_wf_only_wx = assemble_js_text(
        tr_wf_path.read_text(encoding="utf-8"),
        path=tr_wf_path,
        capabilities=no_internal_caps,
        runtime_flags={"research_all": False},
    )
    assert "internal-memory.md" not in tr_wf_only_wx
    assert "_INTERNAL_DIRECT_SERVERS" not in tr_wf_only_wx

    # With original internal libraries + wechat_mp: _INTERNAL_DIRECT_SERVERS stays core-only; wechat_mp is supplementary
    tr_wf_all = assemble_js_text(
        tr_wf_path.read_text(encoding="utf-8"),
        path=tr_wf_path,
        capabilities=everflow_caps,
        runtime_flags={"research_all": True},
    )
    direct_line = next(line for line in tr_wf_all.splitlines() if "_INTERNAL_DIRECT_SERVERS =" in line)
    assert "dalton_wechat_mp" not in direct_line
    assert "_wechatMpUsable" in tr_wf_all
    assert "可按需补充检索公众号文章库（dalton_wechat_mp）" in tr_wf_all

    # 4. 论点变化 & 行业变化: short-circuit uses `short_circuit_eligible == true` (no redundant `counts.internal == 0`),
    #    original-source ok:false rule, and wechat-mp read step placed strictly AFTER AlphaEngine & SEC in both branches
    td_path = REPO_ROOT / "plugins/dalton/skills/dalton-thesis-delta/SKILL.md"
    td_all = assemble_markdown_text(
        td_path.read_text(encoding="utf-8"),
        path=td_path,
        capabilities=everflow_caps,
        runtime_flags={"research_all": True},
    )
    assert "短路判断以脚本输出的 `short_circuit_eligible == true` 为准" in td_all
    assert "counts.internal" not in td_all
    assert "短路前必须核对价格与价带（不得跳过）" in td_all
    assert "公众号文章库的命中结果见数据包、失败记入 `warnings`，均不影响短路），满足时：" in td_all
    assert "原有来源 `ok: false`" in td_all
    assert (
        "每日由 `dalton-thesis-delta`（`collect.py`）统一扫描一次已启用的内部研究来源，并在其后按需补充扫描可选来源 `wechat-mp`"
        in td_all
    )
    assert td_all.index("AlphaEngine 新研报与机构会议纪要") < td_all.index("SEC / 港股与 A 股新公告")
    assert td_all.index("SEC / 港股与 A 股新公告") < td_all.index("公众号文章库（可选来源 `wechat-mp`，按需补充）")

    # Supplemental wechat_mp alone never activates collect.py / commit branch in dalton-thesis-delta
    td_only_wx = assemble_markdown_text(
        td_path.read_text(encoding="utf-8"),
        path=td_path,
        capabilities=no_internal_caps,
        runtime_flags={"research_all": False},
    )
    assert "采集公开增量信息" in td_only_wx
    assert "scripts/collect.py" not in td_only_wx
    assert "collect.py commit" not in td_only_wx

    sd_path = REPO_ROOT / "plugins/dalton/skills/dalton-sector-delta/SKILL.md"
    sd_all = assemble_markdown_text(
        sd_path.read_text(encoding="utf-8"),
        path=sd_path,
        capabilities=everflow_caps,
        runtime_flags={"research_all": True},
    )
    assert "短路条件以 `short_circuit_eligible == true` 为准" in sd_all
    assert "counts.internal == 0" not in sd_all
    assert "公众号文章库的命中结果见数据包、失败记入 `warnings`，均不影响短路" in sd_all
    assert "原有来源 `ok: false`" in sd_all

    sd_only_wx = assemble_markdown_text(
        sd_path.read_text(encoding="utf-8"),
        path=sd_path,
        capabilities=no_internal_caps,
        runtime_flags={"research_all": False},
    )
    assert "通过公开新闻、行业统计与 `WebSearch` / `x_search`" in sd_only_wx
    assert "无需运行 `collect_sector.py`" in sd_only_wx

    # 5. Server-side decide_topic_research_internal_memory & assemble_text:
    #    ONLY dalton_wechat_mp (even alongside dalton_research_all) does NOT trigger internal-memory branch or research_all
    assert decide_topic_research_internal_memory(
        {"dalton_wechat_mp": {"enabled": True, "tools": ["search", "read", "list"]}},
        no_internal_caps,
    ) == {"run": False, "mode": "skip", "discovery_status": "ok"}
    assert decide_topic_research_internal_memory(
        {
            "dalton_wechat_mp": {"enabled": True, "tools": ["search", "read", "list"]},
            "dalton_research_all": {"enabled": True, "tools": ["search"]},
        },
        no_internal_caps,
    ) == {"run": False, "mode": "skip", "discovery_status": "ok"}
    probe_md = "<!-- DALTON_CAP:research_all -->FED_ON<!-- /DALTON_CAP -->"
    assert (
        assemble_text(
            probe_md,
            path=Path("probe.md"),
            capabilities=no_internal_caps,
            discovered_servers={
                "dalton_wechat_mp": {"enabled": True, "tools": ["search", "read", "list"]},
                "dalton_research_all": {"enabled": True, "tools": ["search"]},
            },
        )
        == ""
    )

    # 6. Round 3 skill wording checks: weekly-review places wechat_mp strictly last;
    #    earnings-preview retrieval/template exclude wechat_mp from mandatory sweep & mark row 按需;
    #    bullbear-tracker common-rules moves wechat_mp out of the core connector list sentence.
    wr_core_path = REPO_ROOT / "plugins/dalton/skills/dalton-weekly-review/references/core-five-sources.md"
    wr_core = assemble_markdown_text(
        wr_core_path.read_text(encoding="utf-8"),
        path=wr_core_path,
        capabilities=everflow_caps,
        runtime_flags={"research_all": True},
    )
    assert wr_core.index("### 5. 雪球讨论") < wr_core.index("### 可选来源：公众号文章库（`dalton_wechat_mp`，按需补充）")

    wr_watch_path = REPO_ROOT / "plugins/dalton/skills/dalton-weekly-review/references/watch-rules.md"
    wr_watch = assemble_markdown_text(
        wr_watch_path.read_text(encoding="utf-8"),
        path=wr_watch_path,
        capabilities=everflow_caps,
        runtime_flags={"research_all": True},
    )
    assert wr_watch.index("AlphaEngine 卖方研报") < wr_watch.index("公众号文章库（`dalton_wechat_mp`，按需补充）")

    ep_ret_path = REPO_ROOT / "plugins/dalton/skills/dalton-earnings-preview/references/retrieval.md"
    ep_ret = assemble_markdown_text(
        ep_ret_path.read_text(encoding="utf-8"),
        path=ep_ret_path,
        capabilities=everflow_caps,
        runtime_flags={"research_all": True},
    )
    assert "已启用的原有研究入口均须用" in ep_ret
    assert "公众号文章库（`dalton_wechat_mp`）按需补充" in ep_ret
    assert "标为「按需」" in ep_ret

    ep_tpl_path = REPO_ROOT / "plugins/dalton/skills/dalton-earnings-preview/templates/preview.md"
    ep_tpl = assemble_markdown_text(
        ep_tpl_path.read_text(encoding="utf-8"),
        path=ep_tpl_path,
        capabilities=everflow_caps,
        runtime_flags={"research_all": True},
    )
    assert "| 公众号文章库（`dalton_wechat_mp`，按需） |" in ep_tpl

    bbt_rules_path = REPO_ROOT / "plugins/dalton/skills/dalton-bullbear-tracker/references/common-rules.md"
    bbt_rules = assemble_markdown_text(
        bbt_rules_path.read_text(encoding="utf-8"),
        path=bbt_rules_path,
        capabilities=everflow_caps,
        runtime_flags={"research_all": True},
    )
    core_line = next(line for line in bbt_rules.splitlines() if "内部研究（" in line)
    assert "dalton_wechat_mp" not in core_line
    assert "公众号文章库（`dalton_wechat_mp`）作为可选来源，在全部原有来源之后按需补充采集" in bbt_rules


def test_thesis_delta_skill_config_contract_consistency_with_wechat_mp_supplemental(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """In Everflow `b4_discord_only` with supplemental `dalton-wechat-mp` enabled:
    - `{}` empty discovery -> skill, collect config, and completion contract all take public branch.
    - Only `dalton_wechat_mp` discovered -> supplemental source does NOT satisfy `internal_research`;
      skill, collect config, and completion contract all take public branch.
    - Full connectors discovered -> all three take the `collect.py` + `commit` branch.
    - Non-supplemental extra research plugin (`supplemental: false`) satisfies `internal_research`
      ONLY when actually discovered (not on `{}`).
    """
    from harness.agent.middleware.skills.content import load_skill_content
    from harness.agent.middleware.skills.dalton_registry import DALTON_SKILLS_DIR
    from src.dalton.capabilities import effective_capabilities
    from src.dalton.workflows.contracts import load_contract

    _enable_wechat_mp_env(monkeypatch)
    monkeypatch.setenv("DALTON_BATCH4_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DALTON_BRIDGE_MCP_MODE", "discord_only")

    td_dir = REPO_ROOT / "plugins" / "dalton" / "skills" / "dalton-thesis-delta"
    skill_path = td_dir / "SKILL.md"
    thr_path = td_dir / "config" / "default-thresholds.json"
    skill_raw = skill_path.read_text(encoding="utf-8")
    thr_raw = thr_path.read_text(encoding="utf-8")
    ev_caps = effective_capabilities()

    only_wechat = {
        "dalton_wechat_mp": {"enabled": True, "tools": ["search", "read", "list"]},
    }
    all_discovered = {
        "dalton_company_wiki": {"enabled": True, "tools": ["search", "read", "list"]},
        "dalton_guidepoint": {"enabled": True, "tools": ["search_library"]},
        "dalton_funda_ai": {"enabled": True, "tools": ["search", "read", "list"]},
        "dalton_sales_notes": {"enabled": True, "tools": ["search", "read", "list"]},
        "dalton_tmtb": {"enabled": True, "tools": ["search", "read", "list"]},
        "dalton_alphaengine": {"enabled": True, "tools": ["search_library", "get_document"]},
        "dalton_wechat_mp": {"enabled": True, "tools": ["search", "read", "list"]},
    }

    # 1) `{}` and 2) only supplemental `dalton_wechat_mp`: all three surfaces stay on public branch
    for label, discovered in (("empty", {}), ("only_wechat_mp", only_wechat)):
        sandbox_md = assemble_text(
            skill_raw, path=skill_path, capabilities=ev_caps, discovered_servers=discovered
        )
        host_md = load_skill_content(
            "dalton-thesis-delta",
            [str(DALTON_SKILLS_DIR)],
            discovered_servers=discovered,
        )
        assert host_md == sandbox_md, label
        assert "采集公开增量信息" in sandbox_md, label
        assert "scripts/collect.py" not in sandbox_md, label
        assert "collect.py commit" not in sandbox_md, label

        thr_doc = json.loads(
            assemble_text(thr_raw, path=thr_path, capabilities=ev_caps, discovered_servers=discovered)
        )
        assert thr_doc["_skip_sellside_library"] is True, label
        assert thr_doc["_enabled_internal_routes"] == [], label

        contract = load_contract("dalton-thesis-delta", discovered_servers=discovered)
        contract_text = json.dumps(contract, ensure_ascii=False)
        assert "last_run.json" not in contract_text, label
        assert "updates.log" not in contract_text, label
        assert "material_verdict_requires" in contract["closing"], label

    # 3) Full connectors discovered: all three surfaces stay on collect.py + commit branch
    full_sandbox_md = assemble_text(
        skill_raw, path=skill_path, capabilities=ev_caps, discovered_servers=all_discovered
    )
    full_host_md = load_skill_content(
        "dalton-thesis-delta",
        [str(DALTON_SKILLS_DIR)],
        discovered_servers=all_discovered,
    )
    assert full_host_md == full_sandbox_md
    assert "运行 `collect.py` 补齐增量包" in full_sandbox_md
    assert "scripts/collect.py" in full_sandbox_md
    assert "collect.py commit" in full_sandbox_md

    full_thr_text = assemble_text(
        thr_raw, path=thr_path, capabilities=ev_caps, discovered_servers=all_discovered
    )
    assert full_thr_text == thr_raw

    full_contract = load_contract("dalton-thesis-delta", discovered_servers=all_discovered)
    full_contract_text = json.dumps(full_contract, ensure_ascii=False)
    assert "last_run.json" in full_contract_text
    assert "updates.log" in full_contract_text
    assert "knowledge_docs_if_json" in full_contract["closing"]

    # 4) Extra research plugins (even non-supplemental ones) never satisfy `internal_research`
    #    on their own — `internal_research` depends strictly on built-in research capabilities.
    extra_dir = tmp_path / "extra_plugins"
    acme_dir = extra_dir / "acme-notes"
    acme_dir.mkdir(parents=True)
    (acme_dir / "plugin.json").write_text(
        json.dumps(
            {
                "name": "acme-notes",
                "version": "0.1.0",
                "extensions": {
                    "ai.dalton": {
                        "everflow_default": True,
                        "research_connector": {
                            "route_id": "acme-notes",
                            "server_name": "dalton_acme_notes",
                            "role": "internal_library",
                        },
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (acme_dir / "mcp.json").write_text(
        json.dumps({"mcpServers": {"dalton_acme_notes": {"url": "http://127.0.0.1:9999/mcp"}}}),
        encoding="utf-8",
    )
    (acme_dir / "connector.py").write_text("# stub connector entrypoint\n", encoding="utf-8")
    monkeypatch.setenv("DALTON_EXTRA_PLUGINS_DIR", str(extra_dir))

    for discovered in ({}, {"dalton_acme_notes": {"enabled": True, "tools": ["search", "read"]}}):
        acme_md = assemble_text(
            skill_raw, path=skill_path, capabilities=ev_caps, discovered_servers=discovered
        )
        assert "scripts/collect.py" not in acme_md
        assert "采集公开增量信息" in acme_md
        acme_thr = json.loads(
            assemble_text(thr_raw, path=thr_path, capabilities=ev_caps, discovered_servers=discovered)
        )
        assert acme_thr["_skip_sellside_library"] is True
        assert acme_thr["_enabled_internal_routes"] == []
        assert "last_run.json" not in json.dumps(
            load_contract("dalton-thesis-delta", discovered_servers=discovered), ensure_ascii=False
        )


@pytest.mark.parametrize("rel_path", TARGET_WORKFLOW_JS_FILES)
def test_workflow_js_wechat_mp_capability_on_and_off(
    rel_path: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Workflow JS adds optional `dalton_wechat_mp` when enabled and omits it cleanly when off."""
    path = REPO_ROOT / rel_path
    raw = path.read_text(encoding="utf-8")
    everflow_caps = frozenset(CapabilityId) - {CapabilityId.TRANSCRIPTION}

    _enable_wechat_mp_env(monkeypatch)
    rendered_on = assemble_js_text(
        raw,
        path=path,
        capabilities=everflow_caps,
        runtime_flags={"research_all": True},
    )
    assert "dalton_wechat_mp" in rendered_on
    assert "evidence-and-sources.md" in rendered_on
    assert "、、" not in rendered_on

    monkeypatch.setenv("DALTON_PLUGIN_WECHAT_MP_ENABLED", "false")
    rendered_off = assemble_js_text(
        raw,
        path=path,
        capabilities=everflow_caps,
        runtime_flags={"research_all": True},
    )
    assert "dalton_wechat_mp" not in rendered_off
    assert "公众号文章" not in rendered_off
    assert "、、" not in rendered_off


def test_thesis_delta_collect_original_order_ae_wins_dedup_and_availability(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`dalton-thesis-delta/scripts/collect.py` keeps original ordering, prefers AlphaEngine on duplicate `doc_id`, isolates `wechat-mp` failures, and never passes startup check on `wechat-mp` alone."""
    _reset_env(monkeypatch)
    mod = _load_script_module(
        "test_td_collect_r2",
        "plugins/dalton/skills/dalton-thesis-delta/scripts/collect.py",
    )
    assert not hasattr(mod, "SOURCE_TIER")
    assert not hasattr(mod, "_sort_internal_docs_by_tier")
    assert mod.MIGRATED_ROUTE_TO_SERVER["wechat-mp"] == "dalton_wechat_mp"

    meta = {
        "ticker": "NVDA",
        "name": "NVIDIA",
        "aliases": ["NVDA", "NVIDIA"],
        "sec_forms": ["8-K"],
        "ae_search_in": "title",
    }

    # 1. Only dalton_wechat_mp (or dalton_wechat_mp + dalton_research_all with 0 core internal routes)
    #    -> resolve_researchdata_transport still fails startup check
    fake_mcp_client = types.ModuleType("mcp_client")
    fake_mcp_client.call_mcp_tool_with_error_flag = create_autospec(_flagged_mcp_call_sig, spec_set=True)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mcp_client", fake_mcp_client)

    cfg_only_wx = _write_mcp_cfg(
        tmp_path,
        "mcp_only_wx.json",
        {"dalton_wechat_mp": {"enabled": True, "tools": ["search", "read", "list"]}},
    )
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(cfg_only_wx))
    assert mod.resolve_researchdata_transport()["mode"] is None

    cfg_wx_plus_all = _write_mcp_cfg(
        tmp_path,
        "mcp_wx_plus_all.json",
        {
            "dalton_wechat_mp": {"enabled": True, "tools": ["search", "read", "list"]},
            "dalton_research_all": {"enabled": True, "tools": ["search"]},
        },
    )
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(cfg_wx_plus_all))
    orig_load_thresholds = mod._load_skill_default_thresholds
    monkeypatch.setattr(mod, "_load_skill_default_thresholds", lambda: {"_enabled_internal_routes": []})
    assert mod.resolve_researchdata_transport()["mode"] is None

    # Once a core internal route is enabled, dalton_research_all counts as dedicated transport
    monkeypatch.setattr(mod, "_load_skill_default_thresholds", lambda: {"_enabled_internal_routes": ["sales-notes"]})
    assert mod.resolve_researchdata_transport()["mode"] == "dedicated"
    monkeypatch.setattr(mod, "_load_skill_default_thresholds", orig_load_thresholds)

    # 2. Capability OFF (wechat-mp not mounted) -> original route order preserved verbatim
    cfg_off = _write_mcp_cfg(
        tmp_path,
        "mcp_off.json",
        {"dalton_sales_notes": {"enabled": True, "tools": ["search"]}},
    )
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(cfg_off))
    assert mod._resolve_optional_internal_routes() == []

    def _core_order_bridge(tool_name: str, arguments: dict[str, Any], timeout: int = 120) -> dict[str, Any]:
        _ = (arguments, timeout)
        if tool_name == "dalton_company_wiki.list":
            return {
                "ok": True,
                "data": {"results": [{"document_id": "wiki:w1", "company": "NVDA", "title": "Wiki", "date": "2026-12-01"}]},
            }
        if tool_name == "dalton_funda_ai.search":
            return {
                "ok": True,
                "data": {"results": [{"document_id": "funda:f1", "title": "Funda", "date": "2026-12-02"}]},
            }
        if tool_name == "dalton_sales_notes.search":
            return {
                "ok": True,
                "data": {"results": [{"document_id": "mail:m1", "title": "Sales", "date": "2026-12-06"}]},
            }
        return {"ok": True, "data": {"results": []}}

    off_stub = create_autospec(_bridge_call_sig, spec_set=True)
    off_stub.side_effect = _core_order_bridge
    monkeypatch.setattr(mod, "call_bridge_jsonrpc", off_stub)
    int_off, _ = mod.collect_internal_and_ae(meta, "2026-12-01", "2026-12-06", set(), skip_ae=True)
    # Original INTERNAL_ROUTES order: company-wiki -> funda-ai -> sales-notes (NOT re-sorted by tier!)
    assert list(int_off["new"].keys()) == ["wiki:w1", "funda:f1", "mail:m1"]

    # 3. Capability ON -> wechat-mp appended last; duplicate doc_id keeps AlphaEngine (drops wxmp)
    cfg_on = _write_mcp_cfg(
        tmp_path,
        "mcp_on.json",
        {
            "dalton_sales_notes": {"enabled": True, "tools": ["search"]},
            "dalton_wechat_mp": {"enabled": True, "tools": ["search", "read", "list"]},
        },
    )
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(cfg_on))
    assert mod._resolve_optional_internal_routes() == ["wechat-mp"]

    on_stub = create_autospec(_bridge_call_sig, spec_set=True)
    call_sequence: list[str] = []

    def _on_bridge(tool_name: str, arguments: dict[str, Any], timeout: int = 120) -> dict[str, Any]:
        _ = timeout
        route_tag = f"{tool_name}:{arguments.get('route')}" if tool_name == "research" else tool_name
        call_sequence.append(route_tag)
        if tool_name == "dalton_wechat_mp.search":
            return {
                "ok": True,
                "data": {
                    "results": [
                        {
                            "document_id": "wxmp:90001001",
                            "canonical_id": "alphaengine:90001001",
                            "original_document_id": "90001001",
                            "title": "公众号同源稿（应被 AE 替换）",
                            "date": "2026-12-06",
                            "original_source": "本分阿卓",
                        },
                        {
                            "document_id": "wxmp:90001005",
                            "canonical_id": "alphaengine:90001005",
                            "original_document_id": "90001005",
                            "title": "公众号独有稿",
                            "date": "2026-12-06",
                            "original_source": "本分阿卓",
                        },
                        {
                            "document_id": "wxmp:90001099",
                            "canonical_id": "alphaengine:90001099",
                            "original_document_id": "90001099",
                            "title": "已在 seen 里的旧 AE 文档",
                            "date": "2026-12-03",
                            "original_source": "本分阿卓",
                        },
                    ]
                },
            }
        if tool_name == "research" and arguments.get("route") == "alphaengine":
            return {
                "ok": True,
                "data": {
                    "results": [
                        {
                            "doc_id": "90001001",
                            "title": "AE 同源研报",
                            "publish_time": "2026-12-06",
                            "sources": ["Morgan Stanley"],
                            "document_code": "comment",
                            "type_show_name": "卖方点评",
                            "snippet": "AE 原文摘要",
                        },
                        {
                            "doc_id": "90001088",
                            "title": "历史 wxmp 已读但 AE 仍须保留",
                            "publish_time": "2026-12-05",
                        },
                        {
                            "doc_id": "90002000",
                            "title": "AE 独立研报",
                            "publish_time": "2026-12-06",
                        },
                    ],
                    "has_more": False,
                },
            }
        return _core_order_bridge(tool_name, arguments, timeout)

    on_stub.side_effect = _on_bridge
    monkeypatch.setattr(mod, "call_bridge_jsonrpc", on_stub)

    seen = {"alphaengine:90001099", "wxmp:90001088"}
    assert mod._collect_seen_ae_doc_ids(seen) == {"90001099"}
    internal_data, ae_data = mod.collect_internal_and_ae(
        meta, "2026-12-01", "2026-12-06", seen, skip_ae=False
    )

    # wechat-mp runs strictly AFTER all core routes and AlphaEngine
    assert call_sequence[-1] == "dalton_wechat_mp.search"
    assert call_sequence.index("research:alphaengine") < call_sequence.index("dalton_wechat_mp.search")
    # Core order preserved verbatim + non-duplicate wxmp appended at the very end; duplicate wxmp:90001001 dropped
    assert list(internal_data["new"].keys()) == ["wiki:w1", "funda:f1", "mail:m1", "wxmp:90001005"]
    # Historical wxmp:90001088 in seen does NOT suppress AlphaEngine alphaengine:90001088
    assert list(ae_data["new"].keys()) == [
        "alphaengine:90001001",
        "alphaengine:90001088",
        "alphaengine:90002000",
    ]
    assert ae_data["new"]["alphaengine:90001001"]["sources"] == ["Morgan Stanley"]
    assert ae_data["new"]["alphaengine:90001001"]["type_show_name"] == "卖方点评"

    # 3b. When run_optional=False (as in cmd_collect), SEC runs before collect_optional_wechat_mp
    call_sequence.clear()
    int_no_opt, ae_no_opt = mod.collect_internal_and_ae(
        meta, "2026-12-01", "2026-12-06", seen, skip_ae=False, run_optional=False
    )
    assert "dalton_wechat_mp.search" not in call_sequence
    mod.collect_sec_filings(meta, "2026-12-01", seen)
    mod.collect_optional_wechat_mp(
        meta, "2026-12-01", "2026-12-06", seen, internal_data=int_no_opt, ae_data=ae_no_opt
    )
    assert call_sequence[-1] == "dalton_wechat_mp.search"
    assert "wxmp:90001005" in int_no_opt["new"]
    assert "wxmp:90001001" not in int_no_opt["new"]

    # 4. wechat-mp hit or failure -> never blocks can_short_circuit or enters failed_sources
    wx_only_hit_internal = {
        "status": {
            "sales-notes": {"ok": True, "returned": 0},
            "wechat-mp": {"ok": True, "returned": 1, "optional": True},
        },
        "new": {
            "wxmp:90001005": {"route": "wechat-mp", "title": "公众号独有稿", "date": "2026-12-06"}
        },
    }
    assert mod.can_short_circuit(
        auto_flags=[],
        internal_data=wx_only_hit_internal,
        ae_data={"status": [], "new": {}},
        sec_data={"status": [], "new": {}},
    ) is True

    fail_wx_stub = create_autospec(_bridge_call_sig, spec_set=True)
    fail_wx_stub.side_effect = lambda tool, args, timeout=120: (
        {"ok": False, "error": "E_UPSTREAM_API"}
        if tool == "dalton_wechat_mp.search"
        else {"ok": True, "data": {"results": [], "has_more": False}}
    )
    monkeypatch.setattr(mod, "call_bridge_jsonrpc", fail_wx_stub)

    int_fail_wx, ae_ok = mod.collect_internal_and_ae(
        meta, "2026-12-01", "2026-12-06", set(), skip_ae=True
    )
    assert mod.summarize_source_failures(int_fail_wx, ae_ok) == []
    assert len(mod.summarize_optional_source_warnings(int_fail_wx)) == 1
    assert mod.can_short_circuit(
        auto_flags=[],
        internal_data=int_fail_wx,
        ae_data=ae_ok,
        sec_data={"status": [], "new": {}},
    ) is True


def test_sector_delta_collect_zero_core_fails_and_appends_wechat_mp_last(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`dalton-sector-delta/scripts/collect_sector.py` fails startup when only `wechat-mp` is mounted, preserves core order, and warns on `wechat-mp` failures."""
    _reset_env(monkeypatch)
    mod = _load_script_module(
        "test_sd_collect_r2",
        "plugins/dalton/skills/dalton-sector-delta/scripts/collect_sector.py",
    )
    assert not hasattr(mod, "SOURCE_TIER")

    # 1. Only dalton_wechat_mp mounted -> zero core sources -> fails startup check & cmd_collect exits 2
    cfg_only_wx = _write_mcp_cfg(
        tmp_path,
        "sector_only_wx.json",
        {"dalton_wechat_mp": {"enabled": True, "tools": ["search", "read", "list"]}},
    )
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(cfg_only_wx))
    enabled_only_wx, _, err_only_wx = mod.resolve_enabled_sector_routes()
    assert enabled_only_wx == []
    assert err_only_wx

    ws = tmp_path / "sector_ws"
    (ws / "data").mkdir(parents=True)
    (ws / "data" / "sector.json").write_text(
        json.dumps({"name": "AI Infra", "name_zh": "AI 算力", "unit_id": "u1", "members": []}),
        encoding="utf-8",
    )
    rc = mod.cmd_collect(
        argparse.Namespace(workspace_dir=str(ws), since=None, run_id="r-only-wx", max_terms=6, terms=None)
    )
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["status"] == mod.RESEARCHDATA_TRANSPORT_UNCONFIGURED

    # 2. Core + wechat-mp mounted -> core routes run in original order across all terms, then wechat-mp appended last
    cfg_on = _write_mcp_cfg(
        tmp_path,
        "sector_on.json",
        {
            "dalton_sales_notes": {"enabled": True, "tools": ["search"]},
            "dalton_funda_ai": {"enabled": True, "tools": ["search"]},
            "dalton_wechat_mp": {"enabled": True, "tools": ["search", "read", "list"]},
        },
    )
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(cfg_on))
    enabled_on, _, err_on = mod.resolve_enabled_sector_routes()
    assert err_on == ""
    assert enabled_on == ["sales-notes", "funda-ai", "wechat-mp"]

    call_log: list[tuple[str, str]] = []
    bridge_stub = create_autospec(_bridge_call_sig, spec_set=True)

    def _fake_sector_bridge(tool_name: str, arguments: dict[str, Any], timeout: int = 120) -> dict[str, Any]:
        _ = timeout
        q = str(arguments.get("query") or "")
        call_log.append((tool_name, q))
        if tool_name == "dalton_funda_ai.search" and q == "AI 算力":
            return {"ok": True, "data": {"results": [{"document_id": "funda:f1", "title": "F1", "date": "2026-12-01"}]}}
        if tool_name == "dalton_sales_notes.search" and q == "液冷":
            return {"ok": True, "data": {"results": [{"document_id": "mail:s2", "title": "S2", "date": "2026-12-05"}]}}
        if tool_name == "dalton_wechat_mp.search" and q == "AI 算力":
            return {
                "ok": True,
                "data": {
                    "results": [
                        {"document_id": "wxmp:7001", "canonical_id": "alphaengine:7001", "title": "已见", "date": "2026-12-06"},
                        {"document_id": "wxmp:7002", "canonical_id": "alphaengine:7002", "title": "新公众号", "date": "2026-12-06"},
                    ]
                },
            }
        return {"ok": True, "data": {"results": []}}

    bridge_stub.side_effect = _fake_sector_bridge
    monkeypatch.setattr(mod, "call_bridge_jsonrpc", bridge_stub)

    frag, _ = mod.collect_sector_sources(
        ["AI 算力", "液冷"],
        "2026-12-01",
        "2026-12-06",
        seen={"alphaengine:7001"},
        routes=enabled_on,
    )
    # All core calls finished BEFORE any wechat-mp call; core doc order preserved (f1 before s2), wxmp last
    assert [t for t, _ in call_log] == [
        "dalton_sales_notes.search",
        "dalton_funda_ai.search",
        "dalton_sales_notes.search",
        "dalton_funda_ai.search",
        "dalton_wechat_mp.search",
        "dalton_wechat_mp.search",
    ]
    assert list(frag["new"].keys()) == ["funda:f1", "mail:s2", "wxmp:7002"]

    # 3. Core routes have 0 new docs, wechat-mp returns a hit -> short_circuit_eligible is STILL True,
    #    while wxmp:7002 still enters packet.json!
    wx_only_stub = create_autospec(_bridge_call_sig, spec_set=True)
    wx_only_stub.side_effect = lambda tool, args, timeout=120: (
        {
            "ok": True,
            "data": {
                "results": [
                    {
                        "document_id": "wxmp:7002",
                        "canonical_id": "alphaengine:7002",
                        "title": "公众号独有行业观察",
                        "date": "2026-12-06",
                    }
                ]
            },
        }
        if tool == "dalton_wechat_mp.search"
        else {"ok": True, "data": {"results": []}}
    )
    monkeypatch.setattr(mod, "call_bridge_jsonrpc", wx_only_stub)
    rc_sc = mod.cmd_collect(
        argparse.Namespace(workspace_dir=str(ws), since="2026-12-01", run_id="r-wx-hit-sc", max_terms=6, terms="AI 算力")
    )
    assert rc_sc == 0
    payload_sc = json.loads(capsys.readouterr().out)
    assert payload_sc["short_circuit_eligible"] is True
    packet_sc = json.loads((ws / payload_sc["packet_json"]).read_text(encoding="utf-8"))
    assert "wxmp:7002" in packet_sc["internal"]["new"]

    # 4. Missing MCP config fallback path NEVER includes wechat-mp (keeps original core fallback only),
    #    even when wechat_mp capability is ON and tools.dalton_wechat_mp is importable
    missing_cfg = tmp_path / "does_not_exist_mcp.json"
    fake_tools_pkg = types.ModuleType("tools")
    fake_sn_mod = types.ModuleType("tools.dalton_sales_notes")
    fake_sn_mod.search = create_autospec(_bridge_call_sig, spec_set=True)  # type: ignore[attr-defined]
    fake_wx_mod = types.ModuleType("tools.dalton_wechat_mp")
    fake_wx_mod.search = create_autospec(_bridge_call_sig, spec_set=True)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "tools", fake_tools_pkg)
    monkeypatch.setitem(sys.modules, "tools.dalton_sales_notes", fake_sn_mod)
    monkeypatch.setitem(sys.modules, "tools.dalton_wechat_mp", fake_wx_mod)
    # Force fallback import branch (no connector_transport helper -> servers_cfg is None)
    monkeypatch.setattr(mod._base, "_load_connector_transport_helper", lambda: None)

    _enable_wechat_mp_env(monkeypatch)
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(missing_cfg))
    en_fb_on, _, err_fb_on = mod.resolve_enabled_sector_routes()
    assert err_fb_on == ""
    assert en_fb_on == ["sales-notes"]
    assert "wechat-mp" not in en_fb_on


def test_bullbear_tracker_collect_isolation_original_sort_and_ae_wins_dedup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`dalton-bullbear-tracker/scripts/collect.py` preserves `(owned, score, date)` sort, isolates `wechat-mp` read errors (`E_UPSTREAM_API`) from core routes, and keeps AlphaEngine on duplicate `doc_id`."""
    _reset_env(monkeypatch)
    mod = _load_script_module(
        "test_bbt_collect_r2",
        "plugins/dalton/skills/dalton-bullbear-tracker/scripts/collect.py",
    )
    assert not hasattr(mod, "SOURCE_TIER")
    assert "wechat-mp" in mod.KEYWORD_ROUTES
    assert mod.INTERNAL_ROUTE_SERVERS["wechat-mp"] == "dalton_wechat_mp"

    cfg = {
        "ticker": "MSFT",
        "aliases_regex": r"\bMSFT\b|Microsoft|Azure",
        "alias_terms": ["Microsoft", "MSFT", "Azure"],
        "internal_limit": 20,
        "internal_read_cap_per_route": 2,
        "wiki_min_alias_hits": 2,
        "ae_queries": ["Microsoft Azure"],
        "ae_company_names": ["Microsoft"],
        "sources": {
            "internal_routes": ["tmtb", "sales-notes", "funda-ai", "company-wiki"],
        },
    }

    # 1. Empty core internal_routes -> mounting dalton_wechat_mp does NOT enable internal or optional routes
    cfg_on = _write_mcp_cfg(
        tmp_path,
        "bbt_on.json",
        {"dalton_wechat_mp": {"enabled": True, "tools": ["search", "read", "list"]}},
    )
    monkeypatch.setenv("PTC_WORKSPACE_CONFIG", str(cfg_on))
    empty_core_cfg = {**cfg, "sources": {"internal_routes": []}}
    assert mod._effective_internal_routes(empty_core_cfg) == []
    assert mod._effective_optional_internal_routes(empty_core_cfg) == []

    # Core routes stay strictly core; optional wechat-mp is returned separately via _effective_optional_internal_routes
    assert mod._effective_internal_routes(cfg) == ["tmtb", "sales-notes", "funda-ai", "company-wiki"]
    assert mod._effective_optional_internal_routes(cfg) == ["wechat-mp"]

    # 2. Core read order follows original (owned, score, date) without touching wechat-mp;
    #    collect_optional_wechat_mp runs strictly AFTER core/AE/SEC/X, isolates E_UPSTREAM_API / quota stop,
    #    and dedupes against AE BEFORE read_document so duplicates never consume wechat-mp read cap.
    ws = tmp_path / "ws_bbt"
    run_dir = ws / "research" / "tracker" / "20261206-1100"
    run_dir.mkdir(parents=True)

    bridge_stub = create_autospec(_bridge_call_sig, spec_set=True)

    def _fake_bbt_bridge(tool_name: str, arguments: dict[str, Any], timeout: int = 120) -> dict[str, Any]:
        _ = (arguments, timeout)
        if tool_name == "dalton_company_wiki.list":
            return {
                "ok": True,
                "data": {
                    "results": [
                        {
                            "document_id": "wiki:owned1",
                            "company": "MSFT",
                            "title": "MSFT Owned Wiki",
                            "date": "2026-12-01",
                            "keyword_hits": 1,
                        }
                    ],
                    "has_more": False,
                },
            }
        if tool_name == "dalton_sales_notes.search":
            return {
                "ok": True,
                "data": {
                    "results": [
                        {
                            "document_id": "mail:m1",
                            "title": "MSFT Sales Note",
                            "date": "2026-12-06",
                            "keyword_hits": 5,
                        }
                    ],
                    "has_more": False,
                },
            }
        if tool_name == "dalton_wechat_mp.search":
            return {
                "ok": True,
                "data": {
                    "results": [
                        {
                            "document_id": "wxmp:8001",
                            "canonical_id": "alphaengine:8001",
                            "original_document_id": "8001",
                            "title": "同轮 AE 已命中（去重后不得读全文）",
                            "date": "2026-12-06",
                            "keyword_hits": 15,
                            "original_source": "科技观察",
                        },
                        {
                            "document_id": "wxmp:8002",
                            "canonical_id": "alphaengine:8002",
                            "original_document_id": "8002",
                            "title": "公众号文章 2",
                            "date": "2026-12-06",
                            "keyword_hits": 10,
                            "original_source": "科技观察",
                        },
                        {
                            "document_id": "wxmp:8003",
                            "canonical_id": "alphaengine:8003",
                            "original_document_id": "8003",
                            "title": "公众号文章 3",
                            "date": "2026-12-05",
                            "keyword_hits": 9,
                            "original_source": "科技观察",
                        },
                    ],
                    "has_more": False,
                },
            }
        if tool_name == "research" and arguments.get("route") == "alphaengine":
            return {
                "ok": True,
                "data": {
                    "results": [
                        {
                            "doc_id": "8004",
                            "title": "Microsoft Azure 历史 wxmp 不可压掉 AE",
                            "companies": ["Microsoft"],
                            "publish_time": "2026-12-06",
                        }
                    ],
                    "has_more": False,
                },
            }
        return {"ok": True, "data": {"results": [], "has_more": False}}

    read_order: list[str] = []
    read_stub = create_autospec(_read_doc_sig, spec_set=True)

    def _fake_read(doc_id: str) -> dict[str, Any]:
        read_order.append(doc_id)
        if doc_id == "wxmp:8002":
            return {
                "ok": False,
                "text": "",
                "pages": 1,
                "error": "E_UPSTREAM_API",
                "quota": True,
            }
        return {
            "ok": True,
            "text": "Microsoft Azure growth accelerates for MSFT.",
            "pages": 1,
            "error": None,
            "quota": False,
        }

    bridge_stub.side_effect = _fake_bbt_bridge
    read_stub.side_effect = _fake_read
    monkeypatch.setattr(mod, "call_connector", bridge_stub)
    monkeypatch.setattr(mod, "read_document", read_stub)

    # 2a. Historical wxmp:8004 in seen does NOT suppress alphaengine:8004
    ae_hist, _ = mod.collect_alphaengine(cfg, "2026-12-01", "2026-12-06", {"wxmp:8004"}, {})
    assert "alphaengine:8004" in ae_hist["new"]

    # 2b. Core collect_internal only reads core routes (owned wiki first, then sales-notes); never touches wechat-mp
    internal_err = mod.collect_internal(cfg, "2026-12-01", "2026-12-06", set(), ws, run_dir)
    assert read_order == ["wiki:owned1", "mail:m1"]
    assert "wechat-mp" not in internal_err["status"]

    ae_data = {
        "status": [{"query": "Microsoft Azure", "ok": True, "incomplete": False}],
        "new": {
            "alphaengine:8001": {
                "title": "MS Azure 深度报告",
                "sources": ["Morgan Stanley"],
                "document_code": "comment",
                "snippet": "AE 摘要",
            }
        },
    }

    # 2c. collect_optional_wechat_mp skips duplicate wxmp:8001 BEFORE read_document, hits E_UPSTREAM_API on wxmp:8002,
    #     stops wxmp:8003 via opt_stop_reads, and leaves core status/retry/failed_sources completely untouched
    mod.collect_optional_wechat_mp(
        cfg, "2026-12-01", "2026-12-06", set(), ws, run_dir, internal=internal_err, ae_data=ae_data
    )
    assert read_order == ["wiki:owned1", "mail:m1", "wxmp:8002"]
    assert list(internal_err["new"].keys()) == ["wiki:owned1", "mail:m1"]
    assert internal_err["pending"] == {}
    assert internal_err["status"]["company-wiki"]["incomplete"] is False
    assert internal_err["status"]["sales-notes"]["incomplete"] is False
    assert mod._internal_needs_retry(internal_err) is False
    empty_cons = {"ok": True, "status": "ok", "field_status": {}}
    assert (
        mod.failed_sources(
            internal_err,
            {"status": [], "new": {}},
            {"status": [], "new": {}},
            {"failures": []},
            empty_cons,
            legacy_verbatim=True,
        )
        == []
    )
    warns = mod.optional_source_warnings(internal_err)
    assert len(warns) == 1 and warns[0]["source"] == "wechat-mp" and "E_UPSTREAM_API" in warns[0]["warning"]

    # 3. Same-run AE duplicate wxmp:8001 skipped BEFORE full-text read -> does NOT consume cap=2,
    #    so both wxmp:8002 and wxmp:8003 are read and kept!
    ok_read_order: list[str] = []
    ok_read_stub = create_autospec(_read_doc_sig, spec_set=True)

    def _ok_read(doc_id: str) -> dict[str, Any]:
        ok_read_order.append(doc_id)
        return {
            "ok": True,
            "text": "Microsoft Azure growth accelerates for MSFT.",
            "pages": 1,
            "error": None,
            "quota": False,
        }

    ok_read_stub.side_effect = _ok_read
    monkeypatch.setattr(mod, "read_document", ok_read_stub)

    run_dir2 = ws / "research" / "tracker" / "20261206-1200"
    run_dir2.mkdir(parents=True)
    internal_ok = mod.collect_internal(cfg, "2026-12-01", "2026-12-06", set(), ws, run_dir2)
    mod.collect_optional_wechat_mp(
        cfg, "2026-12-01", "2026-12-06", set(), ws, run_dir2, internal=internal_ok, ae_data=ae_data
    )
    # wxmp:8001 was NEVER read; both wxmp:8002 and wxmp:8003 fit inside cap=2
    assert ok_read_order == ["wiki:owned1", "mail:m1", "wxmp:8002", "wxmp:8003"]
    assert list(internal_ok["new"].keys()) == ["wiki:owned1", "mail:m1", "wxmp:8002", "wxmp:8003"]
    assert "alphaengine:8001" in ae_data["new"]
