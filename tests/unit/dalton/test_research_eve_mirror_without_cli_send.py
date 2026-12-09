"""The old research bridge's Discord mirror sends through its own OpenClaw sender.

``POST /notify`` runs ``research_runtime/scripts/feishu_send_card.py``; after a Feishu send
succeeds it mirrors the card through ``eve_tracking_mirror``. ``cron_command_tasks.send`` was
deleted, so that module carries its own ``_openclaw_send`` until the bridge goes (12-19).
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import create_autospec

import pytest

_RESEARCH_SCRIPTS = Path(__file__).resolve().parents[3] / "scripts" / "dalton" / "research_runtime" / "scripts"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_bridge_mirror_uses_its_own_openclaw_sender(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    (home / "config").mkdir(parents=True)
    (home / "config" / "eve_tracking_mirror.json").write_text(
        json.dumps({"enabled": True, "source_chat_id": "oc_src",
                    "targets": [{"channel": "discord", "target": "user:1"}]}),
        encoding="utf-8",
    )
    monkeypatch.setenv("DALTON_RESEARCH_HOME", str(home))
    monkeypatch.setenv("DALTON_RESEARCH_CODE", str(tmp_path / "code"))
    monkeypatch.setenv("DALTON_DATA_TASK_WORKSPACE", str(home))
    monkeypatch.delenv("EVE_TRACKING_MIRROR", raising=False)
    monkeypatch.setattr(sys, "path", list(sys.path))
    for name in ("eve_tracking_mirror", "cron_command_tasks"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    before = set(sys.modules)
    try:
        # The name feishu_send_card imports, so its mirror call finds this module.
        mirror = _load("eve_tracking_mirror", _RESEARCH_SCRIPTS / "eve_tracking_mirror.py")
        fake_send = create_autospec(mirror._openclaw_send, return_value={"messageId": "m1"})
        monkeypatch.setattr(mirror, "_openclaw_send", fake_send)
        send_card = _load("research_feishu_send_card_mirror_test", _RESEARCH_SCRIPTS / "feishu_send_card.py")
        card = {"header": {"title": {"content": "周度 Tracking"}},
                "body": {"elements": [{"tag": "markdown", "content": "正文"}]}}

        result = send_card._mirror_to_discord("oc_src", "chat_id", card, "周度 Tracking")
    finally:
        for name in set(sys.modules) - before:
            sys.modules.pop(name, None)

    assert result["status"] == "sent", result
    assert result["sent"] == [{"target": "user:1", "messageId": "m1"}]
    assert fake_send.call_count == 1
    item = fake_send.call_args.args[0]
    assert item["channel"] == "discord" and item["target"] == "user:1" and "正文" in item["text"]
