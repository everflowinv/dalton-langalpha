"""Every shipped workflow, assembled as Everflow runs it, fits the script size cap.

full-coverage crossed the upstream 200 KB default on 12-03 and every launch was
refused before it started; this pins the cap against the real assembled sizes.
"""

from pathlib import Path

import pytest
import yaml

from src.dalton.content_assembly import read_assembled_text

REPO_ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = sorted(p for p in (REPO_ROOT / "workflows").glob("*/workflow.js"))


def _dalton_cap() -> int:
    base = yaml.safe_load((REPO_ROOT / "config.yaml").read_text()) or {}
    overlay = yaml.safe_load((REPO_ROOT / "config.dalton.yaml").read_text()) or {}
    cap = (overlay.get("workflow") or {}).get("max_script_bytes")
    if cap is None:
        cap = (base.get("workflow") or {}).get("max_script_bytes")
    return int(cap)


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.parent.name)
def test_assembled_workflow_fits_the_dalton_script_cap(path: Path) -> None:
    size = len(read_assembled_text(path).encode())
    assert size <= _dalton_cap(), f"{path.parent.name} assembles to {size} bytes"
