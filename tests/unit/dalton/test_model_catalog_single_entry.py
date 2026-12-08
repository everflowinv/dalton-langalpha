"""Guard test: Dalton code must read the model catalog through the unified entry (design §3.6 #1)."""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
SCAN_ROOTS = (REPO_ROOT / "src" / "dalton", REPO_ROOT / "scripts" / "dalton")

# Permanent allowlist: catalog compiler, overlay/native loaders, and design A8 factory reads.
PERMANENT_ALLOWLIST: frozenset[str] = frozenset(
    {
        "src/dalton/services/team_model_catalog/compiled.py",
        "src/dalton/llm/overlay.py",
        "src/dalton/llm/native_catalog.py",
        "src/dalton/services/team_model_catalog/service.py",
        "src/dalton/web_search/x_search_direct.py",
    }
)

# Temporary allowlist: files cleared in Steps 4–6 of the lean model registry refactor.
TEMP_ALLOWLIST_STEPS_4_TO_6: frozenset[str] = frozenset(
    {
        "src/dalton/llm/role_policy.py",  # Step 4: remove ModelConfig() fallback
        "src/dalton/deployment_credentials/catalog.py",  # Step 5: LLM._model_config
        "src/dalton/services/openclaw_admin.py",  # Step 5: LLM._model_config
        "src/dalton/services/team_model_catalog/follow.py",  # Step 5: LLM._model_config
        "src/dalton/llm/notional_pricing.py",  # Step 6: NATIVE_OVERLAY_PATH fallback
    }
)

ALLOWED_FILES: frozenset[str] = PERMANENT_ALLOWLIST | TEMP_ALLOWLIST_STEPS_4_TO_6


def _scan_bypass_patterns(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    hits: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            fn = node.func
            if (isinstance(fn, ast.Name) and fn.id == "ModelConfig") or (
                isinstance(fn, ast.Attribute) and fn.attr == "ModelConfig"
            ):
                hits.add("ModelConfig()")
        elif isinstance(node, ast.Attribute):
            if node.attr == "_model_config" and (
                (isinstance(node.value, ast.Name) and node.value.id == "LLM")
                or (isinstance(node.value, ast.Attribute) and node.value.attr == "LLM")
            ):
                hits.add("LLM._model_config")
            elif node.attr == "NATIVE_OVERLAY_PATH":
                hits.add("NATIVE_OVERLAY_PATH")
        elif isinstance(node, ast.Name) and node.id == "NATIVE_OVERLAY_PATH":
            hits.add("NATIVE_OVERLAY_PATH")
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == "NATIVE_OVERLAY_PATH":
                    hits.add("NATIVE_OVERLAY_PATH")
    return hits


def test_catalog_entry_guard_no_bypass_reads() -> None:
    """Reject bare ModelConfig(), LLM._model_config, or NATIVE_OVERLAY_PATH outside allowlist."""
    found: dict[str, list[str]] = {}
    for root in SCAN_ROOTS:
        for py_file in sorted(root.rglob("*.py")):
            hits = _scan_bypass_patterns(py_file)
            if hits:
                rel = py_file.relative_to(REPO_ROOT).as_posix()
                found[rel] = sorted(hits)

    unexpected = {p: hits for p, hits in found.items() if p not in ALLOWED_FILES}
    assert not unexpected, (
        "Dalton files must read the model catalog via LLM.get_model_config() / "
        "get_compiled_catalog_async() / load_dalton_meta(), not bypass it: "
        f"{unexpected}"
    )
