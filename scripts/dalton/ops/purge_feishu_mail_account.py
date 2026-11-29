#!/usr/bin/env python3
"""Admin-only tool to preview or delete research-library mail ingested from one Feishu account.

Per user decision (2026-11-28), sell-side emails ingested from the market-digest owner's
Feishu personal mailbox are retained as company research data on disconnect/account switch.
When removal is explicitly required, an administrator runs this script:
  - Default mode (no ``--apply``): read-only preview listing counts and email IDs only.
  - ``--apply``: deletes only emails, vectors, ledger rows, and unshared images from ``--account``.
Output never contains email bodies, subjects, senders, or snippets.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Sequence

REPO_ROOT = Path(__file__).resolve().parents[3]
RUNTIME_SCRIPTS_DIR = REPO_ROOT / "scripts" / "dalton" / "research_runtime" / "scripts"


def _resolve_default_data_root() -> Path:
    raw = os.environ.get("DALTON_RESEARCH_HOME", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return (Path.home() / "Library" / "Application Support" / "Everflow" / "research").resolve()


def _import_feishu_mail_ingest():
    scripts_str = str(RUNTIME_SCRIPTS_DIR)
    if scripts_str not in sys.path:
        sys.path.insert(0, scripts_str)
    import feishu_mail_ingest as fmi

    return fmi


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="purge_feishu_mail_account",
        description=(
            "Preview (default read-only) or delete (--apply) research-library emails, "
            "vectors, images, and ledger rows ingested from one Feishu account."
        ),
    )
    parser.add_argument(
        "--account",
        required=True,
        help="Feishu provider_account_id to preview or purge.",
    )
    parser.add_argument(
        "--data-root",
        type=Path,
        default=None,
        help="Override research data root (defaults to DALTON_RESEARCH_HOME).",
    )
    parser.add_argument(
        "--digest-output-dir",
        type=Path,
        default=None,
        help="Optional override for digest_*.json output directory.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Execute deletion. Without --apply, runs in read-only preview mode.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output (counts and email IDs only).",
    )
    return parser


def run_cli(argv: Sequence[str] | None = None) -> tuple[int, dict]:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    data_root = args.data_root.expanduser().resolve() if args.data_root else _resolve_default_data_root()
    digest_dir = args.digest_output_dir.expanduser().resolve() if args.digest_output_dir else None
    fmi = _import_feishu_mail_ingest()
    res = fmi.purge_research_library_by_account(
        data_root,
        provider_account_id=str(args.account).strip(),
        apply=bool(args.apply),
        digest_output_dir=digest_dir,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"mode: {res['mode']}")
        print(f"provider_account_id: {res['provider_account_id']}")
        print(f"ok: {res['ok']}")
        for key, val in sorted((res.get("counts") or {}).items()):
            print(f"  {key}: {val}")
        email_ids = res.get("email_ids") or []
        print(f"email_ids ({len(email_ids)}):")
        for eid in email_ids:
            print(f"  - {eid}")
        if res.get("errors"):
            print(f"errors: {len(res['errors'])}")
    return (0 if res.get("ok") else 1), res


def main(argv: Sequence[str] | None = None) -> int:
    code, _res = run_cli(argv)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
