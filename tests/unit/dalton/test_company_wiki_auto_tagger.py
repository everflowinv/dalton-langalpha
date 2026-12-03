"""Tests for shared company-wiki auto_tagger model config validation across self-test, add, and add-file."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import create_autospec

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPTS_DIR = REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "skills" / "company-wiki" / "scripts"


def _load_company_wiki_cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.syspath_prepend(str(SCRIPTS_DIR))
    sys.modules.pop("auto_tagger", None)
    spec = importlib.util.spec_from_file_location(
        "company_wiki_cli_under_test",
        SCRIPTS_DIR / "company_wiki_cli.py",
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    wiki_dir = tmp_path / "wiki"
    monkeypatch.setattr(mod, "WORKSPACE", tmp_path)
    monkeypatch.setattr(mod, "WIKI_DIR", wiki_dir)
    monkeypatch.setattr(mod, "COMPANIES_DIR", wiki_dir / "companies")
    monkeypatch.setattr(mod, "SECTORS_DIR", wiki_dir / "sectors")
    monkeypatch.setattr(mod, "DB_PATH", wiki_dir / "vectors.db")
    monkeypatch.setattr(mod, "JSON_MODE", True)
    return mod


def test_company_wiki_self_test_fails_when_tagger_model_keys_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = _load_company_wiki_cli(monkeypatch, tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    monkeypatch.setattr(
        cli,
        "resolve_embedding_model",
        create_autospec(cli.resolve_embedding_model, return_value=("gemini-embedding-001", 3)),
    )
    monkeypatch.setattr(
        cli,
        "embed_texts",
        create_autospec(cli.embed_texts, return_value=[[0.1, 0.2, 0.3]]),
    )
    base_cfg = {
        "embedding": {"model": "gemini-embedding-001", "dimensions": 3},
        "aliases": {},
        "sectors": [],
    }

    # Missing tagger.model -> ok must be False, error explains cause, and exit code is non-zero
    with pytest.raises(SystemExit) as exc_no_model:
        cli.cmd_self_test(
            SimpleNamespace(),
            {**base_cfg, "tagger": {"enabled": True, "provider": "gemini-api"}},
        )
    assert exc_no_model.value.code == 1
    out_no_model = json.loads(capsys.readouterr().out)
    assert out_no_model["ok"] is False
    assert "FAIL:" in out_no_model["tagger"]
    assert "tagger.model" in out_no_model["tagger"]
    assert "tagger.model" in out_no_model["error"]

    # Missing tagger.agy_model when provider=agy -> ok must be False, error explains cause, non-zero exit
    with pytest.raises(SystemExit) as exc_no_agy:
        cli.cmd_self_test(
            SimpleNamespace(),
            {**base_cfg, "tagger": {"enabled": True, "provider": "agy", "model": "google/gemini-4-hydrogen"}},
        )
    assert exc_no_agy.value.code == 1
    out_no_agy = json.loads(capsys.readouterr().out)
    assert out_no_agy["ok"] is False
    assert "FAIL:" in out_no_agy["tagger"]
    assert "tagger.agy_model" in out_no_agy["tagger"]
    assert "tagger.agy_model" in out_no_agy["error"]

    # Text mode must print concrete error reason instead of "ERROR: unknown" and exit non-zero
    monkeypatch.setattr(cli, "JSON_MODE", False)
    with pytest.raises(SystemExit) as exc_text:
        cli.cmd_self_test(
            SimpleNamespace(),
            {**base_cfg, "tagger": {"enabled": True, "provider": "gemini-api"}},
        )
    assert exc_text.value.code == 1
    text_out = capsys.readouterr().out
    assert "ERROR:" in text_out
    assert "tagger.model" in text_out
    assert "ERROR: unknown" not in text_out
    monkeypatch.setattr(cli, "JSON_MODE", True)

    # Valid config -> ok is True and exits normally without error key
    cli.cmd_self_test(
        SimpleNamespace(),
        {
            **base_cfg,
            "tagger": {
                "enabled": True,
                "provider": "gemini-api",
                "model": "google/gemini-4-hydrogen",
            },
        },
    )
    out_ok = json.loads(capsys.readouterr().out)
    assert out_ok["ok"] is True
    assert "error" not in out_ok
    assert out_ok["tagger"] == "gemini-api:gemini-4-hydrogen"


def test_company_wiki_add_and_add_file_fail_explicitly_without_writing_doc_on_missing_tagger_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli = _load_company_wiki_cli(monkeypatch, tmp_path)
    bad_cfg = {
        "embedding": {"model": "gemini-embedding-001", "dimensions": 3},
        "aliases": {"微软": "MSFT"},
        "sectors": [],
        "tagger": {"enabled": True, "provider": "agy", "model": "google/gemini-4-hydrogen"},
    }

    add_args = SimpleNamespace(
        company="MSFT",
        sector=None,
        type="研报纪要",
        date="2026-12-03",
        content="Azure AI 需求持续强劲",
        source=None,
        source_url=None,
    )
    with pytest.raises(SystemExit) as exc_add:
        cli.cmd_add(add_args, bad_cfg)
    assert exc_add.value.code == 1
    err_add = json.loads(capsys.readouterr().out)
    assert err_add["ok"] is False
    assert "tagger.agy_model" in err_add["error"]
    assert not (tmp_path / "wiki" / "companies" / "MSFT").exists()

    sample_file = tmp_path / "note.txt"
    sample_file.write_text("MSFT 云业务跟踪记录", encoding="utf-8")
    add_file_args = SimpleNamespace(
        company="MSFT",
        sector=None,
        type="纪要文件",
        date="2026-12-03",
        file=str(sample_file),
        keep_original=False,
        ocr=False,
        source=None,
        source_url=None,
    )
    with pytest.raises(SystemExit) as exc_file:
        cli.cmd_add_file(add_file_args, bad_cfg)
    assert exc_file.value.code == 1
    err_file = json.loads(capsys.readouterr().out)
    assert err_file["ok"] is False
    assert "tagger.agy_model" in err_file["error"]
    assert not (tmp_path / "wiki" / "companies" / "MSFT").exists()
