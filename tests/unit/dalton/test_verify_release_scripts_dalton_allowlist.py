"""Core release verifier: `scripts/dalton/` is default-deny and matches the packager."""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
VERIFIER = REPO_ROOT / "scripts/standalone/verify_release_tarball.py"
PACKAGER = REPO_ROOT / "scripts/standalone/package_release.sh"
EXCLUSIONS = REPO_ROOT / "scripts/standalone/release_exclusions.py"
CHECKER = REPO_ROOT / "scripts/dalton/ops/check_core_release_package.py"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _load_verifier():
    return _load("verify_release_tarball_under_test", VERIFIER)


def _packager_allowlist_scripts_dalton() -> set[str]:
    text = PACKAGER.read_text(encoding="utf-8")
    block = text.split("ALLOWLIST_CI=(")[0]
    return {m.group(1) for m in re.finditer(r'^\s*"scripts/dalton/([^"]+)"\s*$', block, re.M)}


def test_verifier_allowlist_matches_packager_allowlist() -> None:
    verifier = _load_verifier()
    assert set(verifier.CORE_SCRIPTS_DALTON_ALLOWED) == _packager_allowlist_scripts_dalton()


def test_scripts_dalton_default_deny() -> None:
    verifier = _load_verifier()
    match = verifier._matches_forbidden_subpath
    assert match(("scripts", "dalton", "log_redaction.py")) is None
    assert match(("scripts", "dalton", "seed_openclaw_data.sh")) is None
    assert match(("scripts", "dalton")) is None
    assert match(("scripts", "dalton", "data_assets")) is None
    assert match(("scripts", "dalton", "data_assets", "scripts")) is None
    assert match(("scripts", "dalton", "data_assets", "scripts", "china_2c_monitor.py")) is None
    assert match(("scripts", "dalton", "data_assets", "scripts", "nested", "helper.py")) is None
    assert match(("scripts", "dalton", "data_assets", "everflow_only.txt")) is None
    for name in ("research_runtime", "ops", "launchd", "some_new_private_tool.py"):
        assert match(("scripts", "dalton", name, "x.py")) == ("scripts", "dalton", name)
    assert match(("scripts", "dalton", "data_assets", "skills", "kweb", "run.py")) == (
        "scripts",
        "dalton",
        "data_assets",
        "skills",
    )
    assert match(("scripts", "dalton", "data_assets", "other.txt")) == (
        "scripts",
        "dalton",
        "data_assets",
        "other.txt",
    )
    assert match(("src", "dalton", "data_jobs", "manifest.yaml")) is None
    for name in ("manifest.yaml", "everflow_defaults.yaml", "workspace.dalton.yaml"):
        assert match(("plugins", "dalton_data", "data_jobs", name)) == ("plugins", "dalton_data")
    assert match(("plugins", "dalton_data", "a.py")) == ("plugins", "dalton_data")
    assert match(("scripts", "standalone", "init.sh")) is None


def test_package_release_keeps_forbidden_scan_lists_out_of_package() -> None:
    """Decision #1: proprietary scan terms and regex rules stay out of package_release.sh and the package."""
    pkg_text = PACKAGER.read_text(encoding="utf-8")
    for literal in (
        "FORBIDDEN_REGEX_PATTERNS",
        "SCAN_TERMS=",
        "everflowinv",
        "/Users/richardlu",
        "/Users/everflow",
    ):
        assert literal not in pkg_text
    assert "check_core_release_package.py" in pkg_text
    assert "--strict-scan" in pkg_text


def test_release_gates_share_one_exclusion_list() -> None:
    """package_release.sh, verify_release_tarball.py and check_core_release_package.py read one list."""
    exclusions = _load("_dalton_release_exclusions", EXCLUSIONS)
    deny = exclusions.RELEASE_DENY_PATHS
    assert "plugins/dalton/skills/dalton-mark-weekly-newenergy" in deny
    assert "scripts/standalone/release_exclusions.py" in deny

    printed = subprocess.run(
        [sys.executable, str(EXCLUSIONS)], capture_output=True, text=True, check=True
    ).stdout.split()
    assert tuple(printed) == deny
    pkg_text = PACKAGER.read_text(encoding="utf-8")
    assert '"${SCRIPT_DIR}/release_exclusions.py"' in pkg_text
    assert "plugins/dalton/skills/" not in pkg_text

    verifier = _load_verifier()
    assert verifier.FORBIDDEN_RELEASE_SUBPATHS == tuple(tuple(p.split("/")) for p in deny)
    assert verifier.FORBIDDEN_CONTENT_PATTERNS is exclusions.LEAK_REGEX_PATTERNS

    checker = _load("check_core_release_package_under_test", CHECKER)
    assert checker.EXPORT_FORBIDDEN_PATHS[: len(deny)] == deny
    assert checker.WHOLE_PACKAGE_FORBIDDEN_REGEX_PATTERNS is exclusions.LEAK_REGEX_PATTERNS
    assert checker.PROPRIETARY_SCAN_TERMS is exclusions.PROPRIETARY_SCAN_TERMS


def test_trimmed_skills_come_from_skill_declarations() -> None:
    """Skills declaring `release: everflow_only` are the ones the Core package trims:
    the six previously declared plus the four Everflow-only industry-weekly report skills."""
    exclusions = _load("_dalton_release_exclusions", EXCLUSIONS)
    expected = (
        "dalton-ai-app-weekly-monitor",
        "dalton-ai-chain-daily",
        "dalton-china-consumer-weekly",
        "dalton-global-consumer-weekly",
        "dalton-humanoid-robot-weekly",
        "dalton-mark-weekly-newenergy",
        "dalton-richard-coverage-weekly",
        "dalton-richard-earnings",
        "dalton-tmeet-weekly-minutes",
        "dalton-tob-industry-weekly",
    )
    assert exclusions.trimmed_skill_names() == expected
    deny_skills = tuple(
        p[len(exclusions.SKILLS_DIR):] for p in exclusions.RELEASE_DENY_PATHS
        if p.startswith(exclusions.SKILLS_DIR)
    )
    assert deny_skills == expected


def test_core_source_scan_finds_everflow_skill_names(tmp_path: Path) -> None:
    checker = _load("check_core_release_package_under_test", CHECKER)
    assert checker.check_core_release_package(repo_root=REPO_ROOT).core_source_skill_name_hits == []

    (tmp_path / "src/harness").mkdir(parents=True)
    (tmp_path / "src/harness/x.py").write_text('NAME = "dalton-richard-earnings"\n', encoding="utf-8")
    (tmp_path / "web/src/__tests__").mkdir(parents=True)
    (tmp_path / "web/src/__tests__/a.test.ts").write_text("'mark-weekly-newenergy'\n", encoding="utf-8")
    hits = checker.check_core_release_package(repo_root=tmp_path).core_source_skill_name_hits
    assert [(h["path"], h["line"]) for h in hits] == [("src/harness/x.py", 1)]

    # Names come from the declarations: a trimmed skill's report profile is caught too.
    skill = tmp_path / "plugins/dalton/skills/dalton-ai-app-weekly-monitor"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: dalton-ai-app-weekly-monitor\nreport_profiles: [ai-app-weekly]\n"
        "release: everflow_only\n---\n",
        encoding="utf-8",
    )
    (tmp_path / "web/src/radar.ts").write_text("const p = 'ai-app-weekly';\n", encoding="utf-8")
    hits = checker.check_core_release_package(repo_root=tmp_path).core_source_skill_name_hits
    assert ("web/src/radar.ts", 1) in [(h["path"], h["line"]) for h in hits]


def test_packaging_reads_the_exported_tree(tmp_path: Path) -> None:
    """The deny list and `.release_trimmed` come from the exported tree's own SKILL.md
    files, and the tarball gate rejects what the package's list names."""
    import io
    import tarfile

    exclusions = _load("_dalton_release_exclusions", EXCLUSIONS)
    skills = tmp_path / exclusions.SKILLS_DIR
    (skills / "only-here").mkdir(parents=True)
    (skills / "only-here" / "SKILL.md").write_text(
        '---\nname: only-here\n"release": "everflow_only"\n---\n', encoding="utf-8"
    )
    (skills / "kept").mkdir()
    (skills / "kept" / "SKILL.md").write_text("---\nname: kept\n---\n", encoding="utf-8")

    printed = subprocess.run(
        [sys.executable, str(EXCLUSIONS), str(tmp_path)], capture_output=True, text=True, check=True
    ).stdout.split()
    assert [p for p in printed if p.startswith(exclusions.SKILLS_DIR)] == [
        exclusions.SKILLS_DIR + "only-here"
    ]
    subprocess.run(
        [sys.executable, str(EXCLUSIONS), "--write-trimmed-skills", str(tmp_path)], check=True
    )
    trimmed = (tmp_path / exclusions.TRIMMED_SKILLS_FILE).read_text(encoding="utf-8")
    assert trimmed == "only-here\n"

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in (
            (exclusions.TRIMMED_SKILLS_FILE, trimmed.encode()),
            (exclusions.SKILLS_DIR + "only-here/SKILL.md", b"x\n"),
            (exclusions.SKILLS_DIR + "kept/SKILL.md", b"x\n"),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    buf.seek(0)
    violations = _load_verifier().inspect_tarball(fileobj=buf)
    assert [v for v in violations if "only-here" in v]
    assert not [v for v in violations if "kept" in v]


def test_core_dalton_code_names_no_person_named_task() -> None:
    """Person-named tasks are declared in the deployment's plugins; ``src/dalton`` names none."""
    checker = _load("check_core_release_package_under_test", CHECKER)
    terms = ("richard-", "mark-weekly")
    assert set(terms) <= set(checker.PROPRIETARY_SCAN_TERMS)
    hits = checker._scan_files_for_terms(
        REPO_ROOT, checker._iter_text_files(REPO_ROOT, ("src/dalton",)), terms
    )
    assert hits == []
