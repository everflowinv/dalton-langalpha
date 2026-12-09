"""Profile-aware default locale for users with no saved ``users.locale``."""

from __future__ import annotations

import inspect
import pathlib

import pytest

from src.dalton.profile import DeploymentProfile
from src.dalton.user_locale import (
    DEFAULT_USER_LOCALE,
    default_user_locale,
    with_default_locale,
)


def test_default_is_zh_cn():
    assert DEFAULT_USER_LOCALE == "zh-CN"


@pytest.mark.parametrize(
    ("app_env", "dalton_profile"),
    [
        ("dalton", ""),
        ("", ""),
        ("", "everflow"),
    ],
)
def test_everflow_profile_fills_null_or_empty_locale_with_zh_cn(
    monkeypatch: pytest.MonkeyPatch,
    app_env: str,
    dalton_profile: str,
):
    monkeypatch.setenv("APP_ENV", app_env)
    monkeypatch.setenv("DALTON_PROFILE", dalton_profile)
    assert default_user_locale() == "zh-CN"

    for value in (None, ""):
        profile = {"name": "A", "timezone": "Asia/Shanghai", "locale": value}
        out = with_default_locale(profile)
        assert out is not None
        assert out["locale"] == "zh-CN"
        assert out["name"] == "A"
        # Input (possibly cached) is not mutated.
        assert profile["locale"] == value

    missing = {"name": "A"}
    out_missing = with_default_locale(missing)
    assert out_missing is not None
    assert out_missing["locale"] == "zh-CN"
    assert "locale" not in missing


@pytest.mark.parametrize(
    ("app_env", "dalton_profile"),
    [
        ("core", ""),
        ("", "core"),
        ("core", "core"),
    ],
)
def test_core_profile_leaves_unset_locale_alone(
    monkeypatch: pytest.MonkeyPatch,
    app_env: str,
    dalton_profile: str,
):
    monkeypatch.setenv("APP_ENV", app_env)
    monkeypatch.setenv("DALTON_PROFILE", dalton_profile)
    assert default_user_locale() is None

    for value in (None, ""):
        profile = {"name": "A", "timezone": "America/New_York", "locale": value}
        out = with_default_locale(profile)
        assert out is profile
        assert out["locale"] == value

    missing = {"name": "A"}
    out_missing = with_default_locale(missing)
    assert out_missing is missing
    assert "locale" not in out_missing


def test_explicit_deployment_profile_argument_overrides_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APP_ENV", "dalton")
    monkeypatch.delenv("DALTON_PROFILE", raising=False)

    assert default_user_locale(DeploymentProfile.CORE) is None
    profile = {"name": "A", "locale": None}
    assert with_default_locale(profile, deployment_profile=DeploymentProfile.CORE) is profile

    monkeypatch.setenv("APP_ENV", "core")
    assert default_user_locale(DeploymentProfile.EVERFLOW) == "zh-CN"
    out = with_default_locale(profile, deployment_profile=DeploymentProfile.EVERFLOW)
    assert out is not None
    assert out["locale"] == "zh-CN"


@pytest.mark.parametrize("dalton_profile", ["everflow", "core"])
def test_saved_locale_is_kept_in_both_profiles(
    monkeypatch: pytest.MonkeyPatch,
    dalton_profile: str,
):
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("DALTON_PROFILE", dalton_profile)
    profile = {"locale": "en-US"}
    assert with_default_locale(profile) is profile


@pytest.mark.parametrize("dalton_profile", ["everflow", "core"])
def test_failed_profile_read_stays_none_in_both_profiles(
    monkeypatch: pytest.MonkeyPatch,
    dalton_profile: str,
):
    monkeypatch.delenv("APP_ENV", raising=False)
    monkeypatch.setenv("DALTON_PROFILE", dalton_profile)
    assert with_default_locale(None) is None


def test_frontend_default_matches():
    ts = pathlib.Path(__file__).resolve().parents[3] / "web/src/lib/dalton/userLocale.ts"
    assert f"DALTON_DEFAULT_USER_LOCALE: Locale = '{DEFAULT_USER_LOCALE}'" in ts.read_text()


def test_ptc_run_applies_default_to_prompt_profile():
    from src.server.handlers.chat import agent_run as ptc_run

    src = inspect.getsource(ptc_run)
    # upstream #860 reads own_profile once and derives user_profile via identity.stated(own_profile)
    i = src.index("user_profile = identity.stated(own_profile)")
    assert "user_profile = with_default_locale(user_profile)" in src[i : i + 400]
