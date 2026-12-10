"""The conftest bridge-env fixture gives back the bridge keys exactly as they were
before the test, whichever way the test touched them:

- a module fixture that undoes ``monkeypatch`` and prunes ``os.environ`` to its own
  snapshot (the shape of ``test_deployment_credentials_api._clean_deployment_env``);
- the test's own ``monkeypatch.setenv`` on a token and on ``DALTON_BRIDGE_ENV_FILE``.

The ``test_z`` checks read the environment from a class-scoped fixture, which is
set up after the earlier tests' teardown and before this test's function fixtures.
Run without ``-n`` so the tests in a class run in order on one worker.
"""

from __future__ import annotations

import os

import pytest

_TOKENS = {
    "DALTON_BRIDGE_TOKEN": "preset-bridge-token",
    "DALTON_BRIDGE_ADMIN_TOKEN": "preset-bridge-admin-token",
}
_KEYS = (*_TOKENS, "DALTON_BRIDGE_ENV_FILE", "GEMINI_API_KEY")


@pytest.fixture(scope="module", autouse=True)
def env_at_module_start():
    return {key: os.environ.get(key) for key in _KEYS}


@pytest.fixture
def snapshot_env_cleanup(monkeypatch: pytest.MonkeyPatch):
    saved = dict(os.environ)
    yield
    monkeypatch.undo()
    for key in list(os.environ):
        if key not in saved:
            os.environ.pop(key, None)


class _PresetBridgeEnv:
    GEMINI: str

    @pytest.fixture(scope="class", autouse=True)
    def preset_bridge_env(self, request: pytest.FixtureRequest):
        with pytest.MonkeyPatch.context() as mp:
            for key, value in {**_TOKENS, "GEMINI_API_KEY": request.cls.GEMINI}.items():
                mp.setenv(key, value)
            mp.setenv("DALTON_BRIDGE_ENV_FILE", "")
            mp.delenv("DALTON_BRIDGE_ENV_FILE")
            yield

    @pytest.fixture(scope="class")
    def env_left_behind(self):
        return {key: os.environ.get(key) for key in _KEYS}

    def test_a_module_fixture_undoes_monkeypatch_and_prunes(self, snapshot_env_cleanup) -> None:
        for key in _TOKENS:
            assert key not in os.environ

    def test_b_test_sets_bridge_keys_on_its_monkeypatch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("DALTON_BRIDGE_TOKEN", "the-tests-own-token")
        monkeypatch.setenv("DALTON_BRIDGE_ENV_FILE", "/nonexistent/the-tests-own.env")

    def test_z_preset_bridge_env_is_back(self, env_left_behind) -> None:
        assert env_left_behind == {
            **_TOKENS,
            "GEMINI_API_KEY": self.GEMINI,
            "DALTON_BRIDGE_ENV_FILE": None,
        }


class TestEmptyGeminiKey(_PresetBridgeEnv):
    GEMINI = ""


class TestNonEmptyGeminiKey(_PresetBridgeEnv):
    GEMINI = "preset-gemini-key"


class TestZAfterPresetClasses:
    @pytest.fixture(scope="class")
    def env_now(self):
        return {key: os.environ.get(key) for key in _KEYS}

    def test_class_presets_do_not_outlive_their_class(self, env_at_module_start, env_now) -> None:
        assert env_now == env_at_module_start
