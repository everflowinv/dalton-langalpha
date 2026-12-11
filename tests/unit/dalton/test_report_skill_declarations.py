"""Report skills declare their report profiles in their own SKILL.md frontmatter.

Core code builds the skill -> profile mapping from those declarations, so a
skill stripped from the core release package is simply absent.
"""

from __future__ import annotations

import shutil
import sys
import types
from pathlib import Path
from unittest.mock import create_autospec

import pytest

from harness.agent.middleware.skills import dalton_registry
from src.dalton.database.automation_reports import (
    GENERAL_CARD_REPORT_PROFILE,
    REPORT_PROFILES,
    validate_report_profile_metadata_for_rest,
)
from src.dalton.report_skills import clear_report_skills_cache, report_skills
from src.dalton.services import report_delivery as rd
from src.dalton.watchlist import task_owner

# One-time expectation: the hard-coded tables these declarations replaced.
_FORMER_EXACT_SKILL_TO_PROFILE = {
    "dalton-ai-finance-daily": "ai-finance-daily",
    "dalton-us-weekly-movers": "us-weekly-movers",
    "dalton-x-accounts-daily": "x-accounts-daily",
    "dalton-humanoid-robot-weekly": "humanoid-robot-weekly",
    "dalton-weekly-trend-impact-scan": "weekly-trend-impact-scan",
    "dalton-ct-semi-sentiment": "ct-semi-sentiment",
    "dalton-china-consumer-weekly": "china-consumer-weekly",
    "dalton-global-consumer-weekly": "global-consumer-weekly",
    "dalton-daily-filing-alert": "daily-filing-alert",
    "dalton-tob-industry-weekly": "tob-industry-weekly",
    "dalton-vip-news-alert": "vip-news-alert",
    "dalton-mark-weekly-newenergy": "mark-weekly-newenergy",
    "dalton-tmeet-weekly-minutes": "tmeet-weekly-minutes",
    "dalton-ai-app-weekly-monitor": "ai-app-weekly",
    "dalton-ai-chain-daily": "ai-chain-daily",
    "dalton-richard-earnings": "richard-earnings",
    "dalton-richard-coverage-weekly": "richard-coverage-weekly",
    "dalton-wiki-auto-ingest": "wiki-auto-ingest",
    "dalton-podcast-weekly": "podcast-weekly",
}
# Former ``_STATIC_REPORT_PROFILES`` in ``automation_reports.py``.
_FORMER_STATIC_REPORT_PROFILES = {
    *_FORMER_EXACT_SKILL_TO_PROFILE.values(),
    "market-digest-am",
    "market-digest-pm",
    "market-alert-ta-screen",
}
_FORMER_OWNER_WATCHLIST_REPORT_PROFILES = {"richard-coverage-weekly", "richard-earnings"}
_FORMER_OWNER_WATCHLIST_SKILLS = {"dalton-richard-coverage-weekly", "dalton-richard-earnings"}

_AUTO_UUID = "11111111-2222-3333-4444-555555555555"
_STRIPPED = "dalton-ai-app-weekly-monitor"


@pytest.fixture(autouse=True)
def _fresh_declarations():
    clear_report_skills_cache()
    yield
    clear_report_skills_cache()


def test_declared_mapping_matches_former_hard_coded_tables() -> None:
    from src.dalton.bullbear_tickers import bullbear_report_profiles

    declared = report_skills()
    multi = {
        "dalton-bullbear-tracker": bullbear_report_profiles(),
        "dalton-market-digest": ("market-digest-am", "market-digest-pm"),
    }
    assert set(declared) == set(_FORMER_EXACT_SKILL_TO_PROFILE) | set(multi)
    for skill, profile in _FORMER_EXACT_SKILL_TO_PROFILE.items():
        assert declared[skill].profiles() == (profile,)
    for skill, profiles in multi.items():
        assert declared[skill].profiles() == profiles
    assert declared["dalton-bullbear-tracker"].inference == "ticker"
    assert declared["dalton-market-digest"].inference == "am_pm"

    owner = [s for s in declared.values() if s.reads_owner_watchlist]
    assert {s.name for s in owner} == _FORMER_OWNER_WATCHLIST_SKILLS
    assert {p for s in owner for p in s.profiles()} == _FORMER_OWNER_WATCHLIST_REPORT_PROFILES


def test_report_profiles_match_former_list_in_everflow() -> None:
    from src.dalton.bullbear_tickers import bullbear_report_profiles

    assert set(REPORT_PROFILES) == (
        _FORMER_STATIC_REPORT_PROFILES
        | set(bullbear_report_profiles())
        | {GENERAL_CARD_REPORT_PROFILE}
    )


def test_ticker_inference_stays_within_declared_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton import bullbear_tickers

    monkeypatch.setattr(
        bullbear_tickers, "bullbear_report_profiles", lambda: ("msft-tracker", "amzn-tracker")
    )
    inst = "完整读取并执行 dalton-bullbear-tracker/SKILL.md"
    assert rd.infer_report_profile(inst, metadata={"ticker": "META"})[0] is None
    assert rd.infer_report_profile(f"{inst}（跟踪 META）")[0] is None
    assert rd.infer_report_profile(inst, metadata={"ticker": "MSFT"})[0] == "msft-tracker"
    with pytest.raises(rd.ReportDeliveryError) as exc_info:
        rd.resolve_report_profile_id(inst, metadata={"ticker": "META"})
    assert exc_info.value.code == "unsupported_ticker"


def test_single_candidate_still_checks_explicit_ticker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton import bullbear_tickers

    monkeypatch.setattr(bullbear_tickers, "bullbear_report_profiles", lambda: ("msft-tracker",))
    inst = "完整读取并执行 dalton-bullbear-tracker/SKILL.md"
    assert rd.infer_report_profile(inst, metadata={"ticker": "META"})[0] is None
    with pytest.raises(rd.ReportDeliveryError) as exc_info:
        rd.resolve_report_profile_id(f"{inst}（跟踪 META）", metadata={"ticker": "META"})
    assert exc_info.value.code == "unsupported_ticker"
    assert rd.resolve_report_profile_id(f"{inst}（跟踪 MSFT）") == "msft-tracker"


def test_ticker_inference_uses_each_skill_own_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.report_skills import ReportSkill

    other = ReportSkill(
        name="acme-ibm-tracker",
        static_profiles=("ibm-tracker",),
        profiles_provider=None,
        inference="ticker",
        reads_owner_watchlist=False,
        shared_helper_scripts=(),
        helper_report_profiles=(),
    )
    real = dict(report_skills())
    monkeypatch.setattr(rd, "report_skills", lambda: {**real, other.name: other})

    inst = "按 acme-ibm-tracker 执行"
    assert rd.extract_report_skills(inst) == ["acme-ibm-tracker"]
    assert rd.infer_report_profile(inst, metadata={"ticker": "IBM"})[0] == "ibm-tracker"
    assert rd.resolve_report_profile_id(inst, metadata={"ticker": "IBM"}) == "ibm-tracker"
    with pytest.raises(rd.ReportDeliveryError) as exc_info:
        rd.resolve_report_profile_id(inst, metadata={"ticker": "MSFT"})
    assert exc_info.value.code == "unsupported_ticker"


def test_am_pm_inference_reads_declaration() -> None:
    inst = "完整读取并执行 dalton-market-digest/SKILL.md"
    assert rd.infer_report_profile(f"{inst} 晨报")[0] == "market-digest-am"
    assert rd.infer_report_profile(f"{inst} 晚报")[0] == "market-digest-pm"
    assert rd.infer_report_profile(inst)[0] is None


def test_only_declared_shared_helper_path_is_exempt() -> None:
    inst = "python dalton-bullbear-tracker/scripts/md_to_report_cards.py --in x.md"
    assert rd.extract_report_skills(inst) == []
    other = "python dalton-market-digest/scripts/md_to_report_cards.py --in x.md"
    assert rd.extract_report_skills(other) == ["dalton-market-digest"]


@pytest.mark.asyncio
async def test_core_package_without_skill_does_not_reject_route_for_task_naming_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.dalton.llm import model_prefs as model_prefs_mod
    from src.server.database import automation as auto_db

    _core_profile(monkeypatch)
    skills_dir = tmp_path / "skills"
    shutil.copytree(dalton_registry.DALTON_SKILLS_DIR, skills_dir)
    shutil.rmtree(skills_dir / _STRIPPED)
    monkeypatch.setattr(dalton_registry, "DALTON_SKILLS_DIR", skills_dir)

    instruction = f"按 {_STRIPPED} 的步骤整理本周 AI 应用变化"
    assert _STRIPPED not in report_skills()
    assert rd.extract_report_skills(instruction) == []
    assert rd.instruction_uses_report_skill(instruction) is False

    monkeypatch.setattr(
        auto_db,
        "get_automation",
        create_autospec(
            auto_db.get_automation,
            return_value={
                "automation_id": _AUTO_UUID,
                "user_id": "user-1",
                "instruction": instruction,
                "metadata": {},
            },
        ),
    )
    result = await model_prefs_mod._validate_report_automation_route_entries(
        "user-1",
        {f"automation:{_AUTO_UUID}": ["discord:user:424242424242424242"]},
        {},
        via_rest=True,
        user_confirmed=False,
    )
    assert result == []


def _core_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "core")
    monkeypatch.setenv("DALTON_PROFILE", "core")


@pytest.mark.asyncio
async def test_capability_off_skill_does_not_reject_route_for_task_naming_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton.llm import model_prefs as model_prefs_mod
    from src.server.database import automation as auto_db

    _core_profile(monkeypatch)
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "false")
    instruction = "完整读取并执行 dalton-market-digest/SKILL.md，定时摘要"
    assert "dalton-market-digest" not in report_skills()
    assert rd.instruction_uses_report_skill(instruction) is False
    assert "market-digest-am" not in REPORT_PROFILES

    monkeypatch.setattr(
        auto_db,
        "get_automation",
        create_autospec(
            auto_db.get_automation,
            return_value={
                "automation_id": _AUTO_UUID,
                "user_id": "user-1",
                "instruction": instruction,
                "metadata": {},
            },
        ),
    )
    result = await model_prefs_mod._validate_report_automation_route_entries(
        "user-1",
        {f"automation:{_AUTO_UUID}": ["discord:user:424242424242424242"]},
        {},
        via_rest=True,
        user_confirmed=False,
    )
    assert result == []


def test_core_package_rejects_profile_of_stripped_skill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _core_profile(monkeypatch)
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "true")
    skills_dir = tmp_path / "skills"
    shutil.copytree(dalton_registry.DALTON_SKILLS_DIR, skills_dir)
    shutil.rmtree(skills_dir / "dalton-richard-earnings")
    monkeypatch.setattr(dalton_registry, "DALTON_SKILLS_DIR", skills_dir)

    assert "richard-earnings" not in REPORT_PROFILES
    assert "ai-finance-daily" in REPORT_PROFILES


def test_owner_watchlist_follows_declaration() -> None:
    base = {"scope": "company", "user_id": "company"}
    assert task_owner.automation_uses_owner_watchlist(
        {**base, "metadata": {"report_profile": {"profile": "richard-earnings"}}}
    )
    assert task_owner.automation_uses_owner_watchlist(
        {**base, "metadata": {}, "instruction": "run dalton-richard-coverage-weekly"}
    )
    assert not task_owner.automation_uses_owner_watchlist(
        {**base, "metadata": {"report_profile": {"profile": "daily-filing-alert"}}}
    )


# One-time expectation: the app's former tables (`reportProfileUtils.ts`,
# `industryReportRadar.ts`, `locales/automation/*.json`) these declarations replaced.
_FORMER_APP_SKILL_PROFILES = _FORMER_STATIC_REPORT_PROFILES
_FORMER_APP_LABELS = {
    "market-digest-am": ("盘前市场摘要", "Pre-Market Digest"),
    "market-digest-pm": ("盘后市场摘要", "Post-Market Digest"),
    "ai-finance-daily": ("AI + 金融日报", "AI + Finance Daily"),
    "us-weekly-movers": ("美股周度异动", "US Weekly Movers"),
    "x-accounts-daily": ("X 账号日报", "X Accounts Daily"),
    "humanoid-robot-weekly": ("人形机器人周报", "Humanoid Robotics Weekly"),
    "weekly-trend-impact-scan": ("周度趋势影响扫描", "Weekly Trend Impact Scan"),
    "ct-semi-sentiment": ("半导体情绪周报", "Semiconductor Sentiment Weekly"),
    "china-consumer-weekly": ("中国消费周报", "China Consumer Weekly"),
    "global-consumer-weekly": ("全球消费周报", "Global Consumer Weekly"),
    "daily-filing-alert": ("每日公告提醒", "Daily Filing Alert"),
    "tob-industry-weekly": ("ToB 行业周报", "ToB Industry Weekly"),
    "vip-news-alert": ("重要资讯快讯", "VIP News Alert"),
    "mark-weekly-newenergy": ("新能源与中概周报", "New Energy & China ADR Weekly"),
    "tmeet-weekly-minutes": ("周会纪要", "Weekly Meeting Minutes"),
    "ai-app-weekly": ("AI 应用周报", "AI Apps Weekly"),
    "ai-chain-daily": ("AI 产业链日报", "AI Supply Chain Daily"),
    "richard-earnings": ("财报日程周报", "Earnings Calendar Weekly"),
    "richard-coverage-weekly": ("重点覆盖周报", "Core Coverage Weekly"),
    "wiki-auto-ingest": ("知识库入库日报", "Wiki Auto-Ingest Daily"),
    "podcast-weekly": ("播客周报", "Podcast Weekly"),
    "market-alert-ta-screen": ("技术面异动筛选", "Technical Alert Screen"),
}
_FORMER_INDUSTRY_WEEKLY_PROFILES = {
    "ai-app-weekly",
    "tob-industry-weekly",
    "china-consumer-weekly",
    "global-consumer-weekly",
    "mark-weekly-newenergy",
    "humanoid-robot-weekly",
    "us-weekly-movers",
}
_FORMER_INDUSTRY_WEEKLY_SKILLS = {
    "dalton-ai-app-weekly-monitor",
    "dalton-tob-industry-weekly",
    "dalton-china-consumer-weekly",
    "dalton-global-consumer-weekly",
    "dalton-mark-weekly-newenergy",
    "dalton-bdc-analyst",
    "dalton-humanoid-robot-weekly",
    "dalton-us-weekly-movers",
}


def _radar(catalog: dict, kind: str) -> tuple[set[str], set[str]]:
    return (
        {p["profile"] for p in catalog["profiles"] if p["radar"] == kind},
        {s["skill"] for s in catalog["radar_skills"] if s["radar"] == kind},
    )


def test_catalog_matches_former_app_tables_in_everflow() -> None:
    from src.dalton.report_skills import report_profile_catalog

    catalog = report_profile_catalog()
    profiles = {p["profile"]: p for p in catalog["profiles"]}
    assert len(profiles) == len(catalog["profiles"])
    # Provider profiles (one per configured ticker) come on top of the former tables.
    provided = {
        name for skill in report_skills().values() if skill.profiles_provider for name in skill.profiles()
    }
    assert provided and all(name.endswith("-tracker") for name in provided)
    assert all(profiles[name]["radar"] is None for name in provided)
    profiles = {name: entry for name, entry in profiles.items() if name not in provided}
    # The picker lists these plus the static general-card-report, as before.
    assert set(profiles) == _FORMER_APP_SKILL_PROFILES
    assert {
        name: (entry["label"]["zh-CN"], entry["label"]["en-US"]) for name, entry in profiles.items()
    } == _FORMER_APP_LABELS
    assert _radar(catalog, "industry_weekly") == (
        _FORMER_INDUSTRY_WEEKLY_PROFILES,
        _FORMER_INDUSTRY_WEEKLY_SKILLS,
    )
    assert _radar(catalog, "owner_watchlist") == (
        _FORMER_OWNER_WATCHLIST_REPORT_PROFILES,
        _FORMER_OWNER_WATCHLIST_SKILLS,
    )


def test_catalog_leaves_out_trimmed_and_disabled_skills(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from src.dalton.report_skills import report_profile_catalog

    _core_profile(monkeypatch)
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "true")
    skills_dir = tmp_path / "skills"
    shutil.copytree(dalton_registry.DALTON_SKILLS_DIR, skills_dir)
    shutil.rmtree(skills_dir / _STRIPPED)
    monkeypatch.setattr(dalton_registry, "DALTON_SKILLS_DIR", skills_dir)
    catalog = report_profile_catalog()
    assert "ai-app-weekly" not in {p["profile"] for p in catalog["profiles"]}
    assert _STRIPPED not in {s["skill"] for s in catalog["radar_skills"]}
    assert "ai-finance-daily" in {p["profile"] for p in catalog["profiles"]}

    clear_report_skills_cache()
    monkeypatch.setenv("DALTON_CAP_FUND_AUTOMATIONS", "false")
    assert "dalton-market-digest" not in {p["skill"] for p in report_profile_catalog()["profiles"]}


def test_report_profiles_route_returns_catalog() -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from src.dalton.app.report_profiles_router import router
    from src.dalton.report_skills import report_profile_catalog
    from src.server.utils.api import get_current_user_id

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_current_user_id] = lambda: "user-1"
    response = TestClient(app).get("/api/v1/dalton/report-profiles")
    assert response.status_code == 200
    assert response.json() == report_profile_catalog()


def test_catalog_lists_provider_profiles_and_skips_a_failing_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton import report_skills as rs

    def skill(name: str, provider: str) -> rs.ReportSkill:
        return rs.ReportSkill(
            name=name,
            static_profiles=(),
            profiles_provider=provider,
            inference="ticker",
            reads_owner_watchlist=False,
            shared_helper_scripts=(),
            helper_report_profiles=(),
        )

    ok = skill("acme-tracker", "acme_tracker_mod:profiles")
    broken = skill("broken-tracker", "acme_tracker_mod:boom")
    def boom() -> tuple[str, ...]:
        raise RuntimeError("config missing")

    module = types.ModuleType("acme_tracker_mod")
    module.profiles = lambda: ("ibm-tracker",)
    module.boom = boom
    monkeypatch.setitem(sys.modules, "acme_tracker_mod", module)
    monkeypatch.setattr(rs, "_enabled_declarations", lambda: [broken, ok])

    assert rs.report_profile_catalog()["profiles"] == [
        {"profile": "ibm-tracker", "skill": "acme-tracker", "label": None, "radar": None}
    ]



def _failing_bullbear_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    from src.dalton import bullbear_tickers

    def boom(*_args: object, **_kwargs: object) -> tuple[str, ...]:
        raise RuntimeError("tracker config unreadable")

    monkeypatch.setattr(bullbear_tickers, "bullbear_report_profiles", boom)


def test_failing_provider_is_unavailable_not_empty(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from src.dalton import report_skills as rs

    _failing_bullbear_provider(monkeypatch)
    with (
        caplog.at_level("WARNING", logger=rs.__name__),
        pytest.raises(rs.ReportProfilesUnavailable),
    ):
        report_skills()["dalton-bullbear-tracker"].profiles()
    assert "dalton-bullbear-tracker" in caplog.text

    # Other skills' profiles stay known; the provider's own may not be judged invalid.
    assert "market-digest-am" in rs.declared_report_profiles()
    assert "market-digest-am" in REPORT_PROFILES
    with pytest.raises(rs.ReportProfilesUnavailable):
        "msft-tracker" in REPORT_PROFILES  # noqa: B015
    assert any(p["skill"] == "dalton-market-digest" for p in rs.report_profile_catalog()["profiles"])


def test_failing_provider_never_switches_the_inferred_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _failing_bullbear_provider(monkeypatch)
    inst = "完整读取并执行 dalton-bullbear-tracker/SKILL.md（跟踪 MSFT）"
    for kwargs in ({}, {"requested_profile": "msft-tracker"}, {"metadata": {"ticker": "MSFT"}}):
        with pytest.raises(rd.ReportDeliveryError) as exc_info:
            rd.resolve_report_profile_id(inst, **kwargs)
        assert exc_info.value.code == "profiles_unavailable"

    # A task on another skill still resolves and validates.
    digest = "完整读取并执行 dalton-market-digest/SKILL.md 晨报"
    assert rd.resolve_report_profile_id(digest) == "market-digest-am"
    with pytest.raises(ValueError, match="retry"):
        validate_report_profile_metadata_for_rest(
            {"report_profile": {"profile": "msft-tracker", "report_targets": ["feishu:chat:oc_abc"]}}
        )


def test_failing_ticker_explainer_falls_back_to_generic_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton import bullbear_tickers

    def boom(*_args: object, **_kwargs: object) -> str:
        raise RuntimeError("tracker config unreadable")

    monkeypatch.setattr(
        bullbear_tickers, "bullbear_report_profiles", lambda *_a, **_k: ("msft-tracker",)
    )
    monkeypatch.setattr(bullbear_tickers, "explain_unsupported_bullbear_ticker", boom)
    inst = "完整读取并执行 dalton-bullbear-tracker/SKILL.md"
    with pytest.raises(rd.ReportDeliveryError) as exc_info:
        rd.resolve_report_profile_id(inst, metadata={"ticker": "META"})
    assert exc_info.value.code == "unsupported_ticker"
    assert "META" in exc_info.value.message


def test_real_provider_raises_when_config_is_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.dalton import bullbear_tickers

    monkeypatch.setattr(bullbear_tickers, "_load_tracker_config", lambda: None)
    with pytest.raises(RuntimeError):
        bullbear_tickers.bullbear_report_profiles()

    # Tracker + one static report skill: the static profile must not be picked instead.
    mixed = (
        "完整读取并执行 dalton-bullbear-tracker/SKILL.md（跟踪 MSFT），"
        "再按 dalton-daily-filing-alert/SKILL.md 运行。"
    )
    with pytest.raises(rd.ReportDeliveryError) as exc_info:
        rd.resolve_report_profile_id(mixed)
    assert exc_info.value.code == "profiles_unavailable"


def test_read_path_warnings_survive_a_failing_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from types import SimpleNamespace

    from src.dalton import settings as dalton_settings
    from src.dalton.services.company_automations import populate_report_and_route_warnings

    _failing_bullbear_provider(monkeypatch)
    monkeypatch.setattr(dalton_settings, "is_dalton_enabled", lambda: True)
    dynamic_meta = {
        "report_profile": {"profile": "msft-tracker", "report_targets": ["feishu:chat:oc_abc"]}
    }
    assert rd.report_profile_route_targets(dynamic_meta) == []
    assert (
        rd.build_missing_report_profile_warning(
            "完整读取并执行 dalton-bullbear-tracker/SKILL.md", dynamic_meta
        )
        is None
    )

    def item(instruction: str, metadata: dict) -> SimpleNamespace:
        return SimpleNamespace(
            engine_kind="agent",
            instruction=instruction,
            metadata=metadata,
            report_delivery_warning=None,
            route_warning=None,
            user_id="",
            scope="personal",
            automation_id=None,
            name="t",
        )

    dynamic = item("完整读取并执行 dalton-bullbear-tracker/SKILL.md", dynamic_meta)
    static = item("按 dalton-daily-filing-alert/SKILL.md 运行。", {})
    asyncio.run(populate_report_and_route_warnings([dynamic, static]))
    assert dynamic.report_delivery_warning is None
    assert static.report_delivery_warning == rd.MISSING_REPORT_PROFILE_WARNING
