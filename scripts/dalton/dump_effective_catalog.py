#!/usr/bin/env python3
"""Dump the effective merged ModelConfig catalog for P0N.1 / P0N.2 equivalence checks."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


async def _run(args: argparse.Namespace) -> int:
    from src.dalton.services.team_model_catalog.compiled import get_compiled_catalog_async

    cfg = (await get_compiled_catalog_async()).model_config
    prefix = args.exclude_prefix.strip()

    llm_config = {
        k: v
        for k, v in sorted(cfg.llm_config.items())
        if not (prefix and k.startswith(prefix))
    }
    flat_providers = dict(sorted(cfg._flat_providers.items()))
    pricing_models = dict(sorted((cfg.manifest.get("models") or {}).items()))

    payload = {
        "llm_config": llm_config,
        "flat_providers": flat_providers,
        "pricing_models": pricing_models,
    }
    print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))
    return 0


async def _run_standalone(args: argparse.Namespace) -> int:
    """Run as a script: the app pool is created closed (the server opens it at startup)."""
    from src.server.database.pool import get_or_create_pool

    pool = get_or_create_pool()
    await pool.open()
    try:
        return await _run(args)
    finally:
        await pool.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Dump effective LangAlpha + Dalton LLM catalog.")
    parser.add_argument(
        "--exclude-prefix",
        default="",
        help="Optional model key prefix to exclude (e.g. 'grok-').",
    )
    args = parser.parse_args(argv)
    return asyncio.run(_run_standalone(args))


if __name__ == "__main__":
    raise SystemExit(main())
