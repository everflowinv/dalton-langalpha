#!/usr/bin/env python3
"""Production entrypoint for dalton-wechat-mp daily incremental sync and nightly backfill."""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[4]
_RESEARCH_CODE = _REPO_ROOT / "scripts" / "dalton" / "research_runtime"
_EXTRA_PLUGINS_DIR = _RESEARCH_CODE / "extra_plugins"
_PLUGIN_SYNC_PATH = _EXTRA_PLUGINS_DIR / "dalton-wechat-mp" / "sync.py"
_DEFAULT_HOST_ENV = Path.home() / ".config" / "dalton" / "research-host.env"


def _load_env_file(path: Path) -> None:
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key and key not in os.environ:
            os.environ[key] = val


def main(argv: list[str] | None = None) -> int:
    os.environ.setdefault("DALTON_RESEARCH_CODE", str(_RESEARCH_CODE))
    os.environ.setdefault("DALTON_EXTRA_PLUGINS_DIR", str(_EXTRA_PLUGINS_DIR))

    host_env_raw = os.environ.get("DALTON_RESEARCH_HOST_ENV_FILE", "").strip()
    _load_env_file(Path(host_env_raw).expanduser() if host_env_raw else _DEFAULT_HOST_ENV)
    repo_env_raw = os.environ.get("DALTON_REPO_ENV_FILE", "").strip()
    _load_env_file(Path(repo_env_raw).expanduser() if repo_env_raw else (_REPO_ROOT / ".env"))

    spec = importlib.util.spec_from_file_location("dalton_wechat_mp_sync", _PLUGIN_SYNC_PATH)
    if spec is None or spec.loader is None:
        print(f"ERROR: cannot load {_PLUGIN_SYNC_PATH}", file=sys.stderr)
        return 1
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return int(mod.main(argv))


if __name__ == "__main__":
    sys.exit(main())
