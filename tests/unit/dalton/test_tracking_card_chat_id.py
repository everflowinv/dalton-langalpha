"""The tracking-card chat that automation completions skip comes from the task manifest's
``automation_skip_chat_env`` (Everflow: ``DALTON_TRACKING_CARD_CHAT_ID``, then the older
``DALTON_EVE_TRACKING_CHAT_ID``). Core's empty manifest names no chat."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from src.dalton.data_jobs import manifest as manifest_mod
from src.dalton.data_jobs.manifest import automation_skip_chat_id


@pytest.fixture(autouse=True)
def _fresh_manifest(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("DALTON_TRACKING_CARD_CHAT_ID", raising=False)
    monkeypatch.delenv("DALTON_EVE_TRACKING_CHAT_ID", raising=False)
    manifest_mod.load_data_task_manifest.cache_clear()
    yield
    manifest_mod.load_data_task_manifest.cache_clear()


def test_unset_returns_empty() -> None:
    assert automation_skip_chat_id() == ""


def test_new_name_bare_or_prefixed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DALTON_TRACKING_CARD_CHAT_ID", "oc_new_bare_123")
    assert automation_skip_chat_id() == "oc_new_bare_123"
    monkeypatch.setenv("DALTON_TRACKING_CARD_CHAT_ID", "feishu:chat:oc_new_prefixed_456")
    assert automation_skip_chat_id() == "oc_new_prefixed_456"


def test_falls_back_to_older_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DALTON_EVE_TRACKING_CHAT_ID", "feishu:chat:oc_legacy_789")
    assert automation_skip_chat_id() == "oc_legacy_789"


def test_new_name_wins_over_older_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DALTON_TRACKING_CARD_CHAT_ID", "oc_primary_wins")
    monkeypatch.setenv("DALTON_EVE_TRACKING_CHAT_ID", "oc_legacy_ignored")
    assert automation_skip_chat_id() == "oc_primary_wins"


def test_core_manifest_names_no_chat(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr(manifest_mod, "DEPLOYMENT_MANIFEST_PATH", tmp_path / "absent" / "manifest.yaml")
    manifest_mod.load_data_task_manifest.cache_clear()
    monkeypatch.setenv("DALTON_TRACKING_CARD_CHAT_ID", "oc_set_but_undeclared")
    assert automation_skip_chat_id() == ""
