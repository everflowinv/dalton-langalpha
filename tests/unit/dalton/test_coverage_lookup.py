"""Shared coverage.yaml lookup used by the Dalton skill scripts."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SKILLS_DIR = REPO_ROOT / "plugins" / "dalton" / "skills"
LOOKUP_SCRIPT = SKILLS_DIR / "dalton-conventions" / "scripts" / "coverage_lookup.py"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


lookup = _load(LOOKUP_SCRIPT, "coverage_lookup_under_test")


def _touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("companies: []\n", encoding="utf-8")
    return path


@pytest.fixture
def ws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A workspace dir with a sibling Home/, used as cwd."""
    workspace = tmp_path / "META"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    monkeypatch.delenv(lookup.COVERAGE_PATH_ENV, raising=False)
    return workspace


def test_explicit_path_is_used_alone(ws: Path) -> None:
    _touch(ws / "dalton" / "coverage.yaml")
    missing = ws / "nope.yaml"
    assert lookup.coverage_candidates(missing) == [missing]
    assert lookup.find_coverage_file(missing) is None
    given = _touch(ws / "given.yaml")
    assert lookup.find_coverage_file(given) == given


def test_default_order(ws: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert lookup.find_coverage_file() is None

    _touch(ws / "config" / "dalton" / "coverage.yaml")
    assert lookup.find_coverage_file() == Path("config/dalton/coverage.yaml")
    assert lookup.find_coverage_file(repo_fallback=False) is None

    _touch(ws.parent / "Home" / "dalton" / "coverage.yaml")
    assert lookup.find_coverage_file() == Path("../Home/dalton/coverage.yaml")

    _touch(ws / "dalton" / "coverage.yaml")
    assert lookup.find_coverage_file() == Path("dalton/coverage.yaml")

    extra = _touch(ws / "state" / "coverage.yaml")
    assert lookup.find_coverage_file(extra=(extra,)) == extra

    env_file = _touch(ws / "env.yaml")
    monkeypatch.setenv(lookup.COVERAGE_PATH_ENV, str(env_file))
    assert lookup.find_coverage_file(extra=(extra,)) == env_file


def test_workspace_dir_candidates_come_before_cwd(
    ws: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _touch(ws / "dalton" / "coverage.yaml")
    other = tmp_path / "other_ws"
    other.mkdir()
    home_cov = _touch(tmp_path / "Home" / "dalton" / "coverage.yaml")
    found = lookup.find_coverage_file(workspace_dir=other)
    assert found is not None and found.resolve() == home_cov.resolve()

    own = _touch(other / "dalton" / "coverage.yaml")
    assert lookup.find_coverage_file(workspace_dir=other) == own


def test_skill_scripts_share_the_lookup(ws: Path) -> None:
    """The skill scripts' own lookups resolve through the shared function."""
    home = ws.parent / "Home" / "dalton" / "coverage.yaml"
    home.parent.mkdir(parents=True)
    home.write_text("companies:\n  - ticker: HOME\n    tier: core\n", encoding="utf-8")
    own = ws / "dalton" / "coverage.yaml"
    own.parent.mkdir(parents=True)
    own.write_text("companies:\n  - ticker: OWN\n    tier: core\n", encoding="utf-8")

    calendar = _load(
        SKILLS_DIR / "dalton-earnings-calendar" / "scripts" / "calendar_state.py", "cal_under_test"
    )
    assert calendar._default_coverage_path() == Path("dalton/coverage.yaml")

    movers = _load(
        SKILLS_DIR / "dalton-weekly-review" / "scripts" / "screen_movers.py", "wr_movers_under_test"
    )
    entries, _groups, _skipped = movers.load_universe_from_coverage(None)
    assert [e["ticker"] for e in entries] == ["OWN"]

    quant = _load(SKILLS_DIR / "dalton-stock-move" / "scripts" / "move_quant.py", "mq_under_test")
    assert [c["ticker"] for c in quant.load_coverage_yaml(None)] == ["OWN"]
