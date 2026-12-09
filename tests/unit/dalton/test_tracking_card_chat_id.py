"""Unit tests for DALTON_TRACKING_CARD_CHAT_ID and legacy DALTON_EVE_TRACKING_CHAT_ID fallback."""

from __future__ import annotations

import logging

import pytest

from src.dalton import settings as dalton_settings


def test_tracking_card_chat_id_unset_returns_empty_without_warning(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.delenv("DALTON_TRACKING_CARD_CHAT_ID", raising=False)
    monkeypatch.delenv("DALTON_EVE_TRACKING_CHAT_ID", raising=False)
    monkeypatch.setattr(dalton_settings, "_LEGACY_TRACKING_CHAT_ID_WARNED", False)

    with caplog.at_level(logging.WARNING, logger="src.dalton.settings"):
        assert dalton_settings.get_tracking_card_chat_id() == ""
        assert dalton_settings.get_eve_tracking_chat_id() == ""

    assert not [r for r in caplog.records if "DALTON_EVE_TRACKING_CHAT_ID" in r.getMessage()]


def test_tracking_card_chat_id_new_env_var_normalized_without_warning(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("DALTON_TRACKING_CARD_CHAT_ID", "oc_new_bare_123")
    monkeypatch.delenv("DALTON_EVE_TRACKING_CHAT_ID", raising=False)
    monkeypatch.setattr(dalton_settings, "_LEGACY_TRACKING_CHAT_ID_WARNED", False)

    with caplog.at_level(logging.WARNING, logger="src.dalton.settings"):
        assert dalton_settings.get_tracking_card_chat_id() == "oc_new_bare_123"
        monkeypatch.setenv("DALTON_TRACKING_CARD_CHAT_ID", "feishu:chat:oc_new_prefixed_456")
        assert dalton_settings.get_tracking_card_chat_id() == "oc_new_prefixed_456"
        assert dalton_settings.get_eve_tracking_chat_id() == "oc_new_prefixed_456"

    assert not [r for r in caplog.records if "DALTON_EVE_TRACKING_CHAT_ID" in r.getMessage()]


def test_tracking_card_chat_id_falls_back_to_legacy_and_warns_once(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.delenv("DALTON_TRACKING_CARD_CHAT_ID", raising=False)
    monkeypatch.setenv("DALTON_EVE_TRACKING_CHAT_ID", "feishu:chat:oc_legacy_789")
    monkeypatch.setattr(dalton_settings, "_LEGACY_TRACKING_CHAT_ID_WARNED", False)

    with caplog.at_level(logging.WARNING, logger="src.dalton.settings"):
        assert dalton_settings.get_tracking_card_chat_id() == "oc_legacy_789"
        assert dalton_settings.get_tracking_card_chat_id() == "oc_legacy_789"
        assert dalton_settings.get_eve_tracking_chat_id() == "oc_legacy_789"

    deprecation_logs = [
        r.getMessage()
        for r in caplog.records
        if "DALTON_EVE_TRACKING_CHAT_ID" in r.getMessage()
    ]
    assert len(deprecation_logs) == 1
    assert "DALTON_TRACKING_CARD_CHAT_ID" in deprecation_logs[0]


def test_tracking_card_chat_id_prefers_new_over_legacy_and_warns_once(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("DALTON_TRACKING_CARD_CHAT_ID", "oc_primary_wins")
    monkeypatch.setenv("DALTON_EVE_TRACKING_CHAT_ID", "oc_legacy_ignored")
    monkeypatch.setattr(dalton_settings, "_LEGACY_TRACKING_CHAT_ID_WARNED", False)

    with caplog.at_level(logging.WARNING, logger="src.dalton.settings"):
        assert dalton_settings.get_tracking_card_chat_id() == "oc_primary_wins"
        assert dalton_settings.get_tracking_card_chat_id() == "oc_primary_wins"
        # Startup warnings do not raise and do not duplicate the one-time deprecation notice.
        dalton_settings.log_dalton_startup_warnings()

    deprecation_logs = [
        r.getMessage()
        for r in caplog.records
        if "DALTON_EVE_TRACKING_CHAT_ID" in r.getMessage()
    ]
    assert len(deprecation_logs) == 1
    assert "DALTON_TRACKING_CARD_CHAT_ID" in deprecation_logs[0]
