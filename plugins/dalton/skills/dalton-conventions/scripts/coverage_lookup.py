"""Find the coverage list file (``coverage.yaml``) for Dalton skill scripts.

Every skill script that reads the coverage list uses the same lookup order:

1. the explicit path (``--coverage``), used as given;
2. ``$DALTON_COVERAGE_PATH``;
3. ``<workspace>/dalton/coverage.yaml`` and ``<workspace>/../Home/dalton/coverage.yaml``
   when the caller passes a workspace directory;
4. caller-specific extra candidates;
5. ``dalton/coverage.yaml`` and ``../Home/dalton/coverage.yaml`` relative to the
   current directory (the workspace when a skill runs in the sandbox);
6. ``config/dalton/coverage.yaml`` relative to the current directory (the repo's
   bundled list), unless the caller passes ``repo_fallback=False``.

Skill scripts import it with::

    sys.path.append(str(Path(__file__).resolve().parents[2] / "dalton-conventions" / "scripts"))
    from coverage_lookup import find_coverage_file
"""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path

COVERAGE_PATH_ENV = "DALTON_COVERAGE_PATH"
REPO_COVERAGE_PATH = Path("config/dalton/coverage.yaml")


def coverage_candidates(
    explicit: str | Path | None = None,
    *,
    workspace_dir: str | Path | None = None,
    extra: Iterable[str | Path] = (),
    repo_fallback: bool = True,
) -> list[Path]:
    """Return the ordered candidate paths (for lookup and for "searched" messages)."""
    if explicit:
        return [Path(explicit)]
    candidates: list[Path] = []
    env_path = os.environ.get(COVERAGE_PATH_ENV)
    if env_path:
        candidates.append(Path(env_path))
    if workspace_dir is not None:
        ws = Path(workspace_dir)
        candidates += [ws / "dalton" / "coverage.yaml", ws / ".." / "Home" / "dalton" / "coverage.yaml"]
    candidates += [Path(p) for p in extra]
    candidates += [Path("dalton/coverage.yaml"), Path("../Home/dalton/coverage.yaml")]
    if repo_fallback:
        candidates.append(REPO_COVERAGE_PATH)
    return candidates


def find_coverage_file(
    explicit: str | Path | None = None,
    *,
    workspace_dir: str | Path | None = None,
    extra: Iterable[str | Path] = (),
    repo_fallback: bool = True,
) -> Path | None:
    """Return the first existing coverage file, or ``None`` when none exists."""
    candidates = coverage_candidates(
        explicit, workspace_dir=workspace_dir, extra=extra, repo_fallback=repo_fallback
    )
    return next((p for p in candidates if p.is_file()), None)
