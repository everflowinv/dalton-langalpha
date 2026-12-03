#!/usr/bin/env python3
"""Read-only workspace file exporter for blind ``check_draft`` evaluation.

Exports every workspace file that ``run_check_draft`` reads via its filesystem
backend into a local directory so ``run_blind.py`` can run against
``LocalDirBackend`` without touching the production workspace or database rows:

1. The target draft markdown (``--draft-path``)
2. Default and explicit-path ``facts.md`` files discovered by
   ``_resolve_facts_markdown`` rules
3. Referenced ``.xlsx`` model files discovered by
   ``_load_referenced_model_cells`` and ``_check_unrecalculated_models`` rules
4. Evidence reference bodies discovered by ``_load_evidence_ref_bodies`` rules
   from the latest valid ``thesis`` knowledge document

Reads persisted workspace files through ``FilePersistenceService.get_file_content``
and ``resolve_file_bytes`` (supporting inline Postgres columns, object-storage
blobs, and packed blobs). Strictly read-only: never modifies the database or
remote workspace.

Example:
    .venv/bin/python scripts/dalton/evals/check_draft_blind/export_workspace.py \\
        --workspace-id <WORKSPACE_UUID> \\
        --draft-path drafts/2026-10-01-memo.md \\
        --out /tmp/blind_sample_hk
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import posixpath
import re
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.dalton.database.knowledge import latest_valid_version  # noqa: E402
from src.dalton.publish.numbers import (  # noqa: E402
    parse_facts_ledger,
    parse_footnotes,
)
from src.server.database.pool import get_or_create_pool  # noqa: E402
from src.server.database.workspace import get_workspace  # noqa: E402
from src.server.services.persistence.file import FilePersistenceService  # noqa: E402
from src.server.services.persistence.resolve import resolve_file_bytes  # noqa: E402

_MODEL_REF_RE = re.compile(
    r"\bmodel:([^\s,;)}\]>#!]+\.xlsx[#!][^\n,;)}\]>（(]+?!\$?[A-Za-z]{1,3}\$?\d+|[^\s,;)}\]>#!]+\.xlsx[#!][^\s,;)}\]>#（(]+)",
    re.IGNORECASE,
)
_EXPLICIT_FACTS_PATH_REF_RE = re.compile(
    r"(?:f:)?(?<![A-Za-z0-9_./-])((?:[\w./-]+[./])?facts\.md)#([A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)


def _load_dotenv_if_present() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    env_path = REPO_ROOT / ".env"
    if env_path.is_file():
        load_dotenv(env_path, override=False)


def normalize_rel_path(path: str | None) -> str:
    """Normalize a workspace-relative POSIX path, returning ``""`` on traversal."""
    raw = str(path or "").replace("\\", "/").strip()
    if not raw or "\x00" in raw:
        return ""
    stripped = raw.lstrip("/")
    if not stripped:
        return ""
    norm = posixpath.normpath(stripped)
    if norm in ("", ".", "..") or norm.startswith("../"):
        return ""
    return norm


def derive_convention_facts_paths(draft_path: str) -> list[str]:
    """Mirror ``_derive_convention_facts_paths`` in ``src/dalton/publish/service.py``."""
    norm_draft = normalize_rel_path(draft_path)
    if not norm_draft:
        return []
    draft_dir = posixpath.dirname(norm_draft)
    draft_name = posixpath.basename(norm_draft)
    if not draft_name.lower().endswith(".md"):
        return []
    stem = draft_name[:-3]
    if not stem:
        return []
    paths: list[str] = []
    if posixpath.basename(draft_dir) == "drafts":
        parent_prefix = posixpath.dirname(draft_dir)
        if stem.endswith("-memo") and len(stem) > len("-memo"):
            d_part = stem[: -len("-memo")]
            fc_path = (
                f"{parent_prefix}/research/{d_part}-fc/facts.md"
                if parent_prefix
                else f"research/{d_part}-fc/facts.md"
            )
            paths.append(fc_path)
        sidecar_path = f"{draft_dir}/{stem}.facts.md"
        if sidecar_path not in paths:
            paths.append(sidecar_path)
    return paths


def extract_referenced_model_paths(
    draft_text: str, facts_text: str | None = None
) -> list[str]:
    """Collect workspace paths of all ``model:`` files referenced in draft or facts."""
    specs: list[str] = []
    seen_specs: set[str] = set()

    def _add_spec(raw_target: str) -> None:
        t = raw_target.strip()
        if not t.startswith("model:"):
            return
        m_spec = t.split(":", 1)[1].strip()
        if m_spec and m_spec not in seen_specs:
            seen_specs.add(m_spec)
            specs.append(m_spec)

    if draft_text:
        for raw_bundle in parse_footnotes(draft_text).values():
            for target in raw_bundle.split(";"):
                _add_spec(target)
        for match in _MODEL_REF_RE.finditer(draft_text):
            _add_spec(f"model:{match.group(1)}")

    if facts_text:
        for row in parse_facts_ledger(facts_text).values():
            for target in str(row.get("ref") or "").split(";"):
                _add_spec(target)
        for match in _MODEL_REF_RE.finditer(facts_text):
            _add_spec(f"model:{match.group(1)}")

    paths: list[str] = []
    seen_paths: set[str] = set()
    for m_spec in specs:
        if "#" in m_spec:
            raw_path = m_spec.split("#", 1)[0]
        elif "!" in m_spec:
            raw_path = m_spec.split("!", 1)[0]
        else:
            raw_path = m_spec
        norm_p = normalize_rel_path(raw_path)
        if norm_p and norm_p not in seen_paths:
            seen_paths.add(norm_p)
            paths.append(norm_p)
    return paths


def _is_legacy_thesis_evidence(ev: dict[str, Any]) -> bool:
    src = ev.get("source")
    if not isinstance(src, dict):
        return False
    if str(src.get("type") or "").strip().lower() == "legacy_thesis":
        return True
    ref = src.get("ref")
    return isinstance(ref, dict) and str(ref.get("path") or "").strip().replace("\\", "/").startswith("sources/legacy/")


def _is_draft_self_ref(ref_path: str, draft_path: str) -> bool:
    norm_ref = normalize_rel_path(ref_path)
    norm_draft = normalize_rel_path(draft_path)
    if not norm_ref or not norm_draft:
        return False
    draft_base = norm_draft.rsplit("/", 1)[-1]
    return norm_ref == norm_draft or bool(draft_base and norm_ref == f"drafts/{draft_base}")


def extract_evidence_ref_paths(
    thesis_doc: dict[str, Any] | None, *, draft_path: str = ""
) -> list[str]:
    """Collect workspace paths from ``thesis.json`` ``evidence[].source.ref``."""
    if not isinstance(thesis_doc, dict):
        return []
    paths: list[str] = []
    seen: set[str] = set()
    for ev in thesis_doc.get("evidence") or []:
        if not isinstance(ev, dict) or _is_legacy_thesis_evidence(ev):
            continue
        src = ev.get("source")
        if not isinstance(src, dict):
            continue
        ref = src.get("ref")
        raw_path = (
            str(ref.get("path") or "").strip()
            if isinstance(ref, dict)
            else (ref.strip() if isinstance(ref, str) else "")
        )
        if not raw_path or _is_draft_self_ref(raw_path, draft_path):
            continue
        norm_p = normalize_rel_path(raw_path)
        if norm_p and norm_p not in seen:
            seen.add(norm_p)
            paths.append(norm_p)
    return paths


async def read_persisted_workspace_file(
    workspace_id: str,
    owner_user_id: str,
    file_path: str,
) -> bytes | None:
    """Read a persisted workspace file via DB metadata + object-storage byte resolver."""
    norm_path = normalize_rel_path(file_path)
    if not norm_path:
        return None
    record = await FilePersistenceService.get_file_content(workspace_id, norm_path)
    if not record:
        return None
    return await resolve_file_bytes(record, user_id=owner_user_id)


def _write_exported_file(out_root: Path, rel_path: str, data: bytes) -> Path:
    norm = normalize_rel_path(rel_path)
    if not norm:
        raise ValueError(f"Refusing to write unsafe export path: {rel_path!r}")
    root_resolved = out_root.resolve()
    target = (root_resolved / norm).resolve()
    if target == root_resolved or not target.is_relative_to(root_resolved):
        raise ValueError(f"Export path escapes output directory {root_resolved}: {rel_path!r}")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


async def export_workspace_for_check_draft(
    *,
    workspace_id: str,
    draft_path: str,
    out_dir: str | Path,
    facts_path: str | None = None,
) -> dict[str, Any]:
    """Export all workspace files needed by ``run_check_draft`` into ``out_dir``."""
    ws_id = str(workspace_id or "").strip()
    norm_draft = normalize_rel_path(draft_path)
    if not ws_id:
        raise ValueError("workspace_id is required")
    if not norm_draft:
        raise ValueError(f"Invalid draft_path: {draft_path!r}")

    ws = await get_workspace(ws_id)
    if ws is None:
        raise RuntimeError(f"Workspace not found: {ws_id}")
    owner_user_id = str(ws.get("user_id") or "").strip()
    if not owner_user_id:
        raise RuntimeError(f"Workspace {ws_id} has no owner user_id")

    out_root = Path(out_dir).expanduser().resolve()
    out_root.mkdir(parents=True, exist_ok=True)

    exported: dict[str, dict[str, Any]] = {}
    missing: list[dict[str, str]] = []
    read_cache: dict[str, bytes | None] = {}

    async def _fetch_and_export(
        rel_path: str, *, category: str, record_missing: bool = True
    ) -> bytes | None:
        norm_p = normalize_rel_path(rel_path)
        if not norm_p:
            return None
        if norm_p not in read_cache:
            read_cache[norm_p] = await read_persisted_workspace_file(
                ws_id, owner_user_id, norm_p
            )
        raw = read_cache[norm_p]
        if raw is None:
            if record_missing and not any(m["path"] == norm_p for m in missing):
                missing.append({"path": norm_p, "category": category})
            return None
        if norm_p not in exported:
            _write_exported_file(out_root, norm_p, raw)
            exported[norm_p] = {
                "path": norm_p,
                "category": category,
                "size_bytes": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
            }
        return raw

    # 1. Draft markdown (required)
    draft_bytes = await _fetch_and_export(norm_draft, category="draft")
    if draft_bytes is None:
        raise FileNotFoundError(
            f"Draft file not found in persisted workspace_files: {norm_draft}"
        )
    draft_text = draft_bytes.decode("utf-8")

    # 2. Facts markdown (mirroring _resolve_facts_markdown)
    default_facts_text: str | None = None
    default_facts_path: str | None = None
    draft_dir = posixpath.dirname(norm_draft)
    if draft_dir == ".":
        draft_dir = ""

    default_candidates: list[str] = []
    if facts_path and facts_path.strip():
        norm_fp = normalize_rel_path(facts_path)
        if norm_fp:
            default_candidates.append(norm_fp)
    for conv_p in derive_convention_facts_paths(norm_draft):
        if conv_p not in default_candidates:
            default_candidates.append(conv_p)
    if draft_dir:
        dir_facts = f"{draft_dir}/facts.md"
        if dir_facts not in default_candidates:
            default_candidates.append(dir_facts)

    explicit_facts_norm = normalize_rel_path(facts_path) if facts_path and facts_path.strip() else ""
    for cand in default_candidates:
        raw = await _fetch_and_export(
            cand,
            category="facts_default",
            record_missing=(cand == explicit_facts_norm),
        )
        if raw is not None:
            try:
                txt = raw.decode("utf-8")
            except UnicodeDecodeError:
                txt = ""
            if txt.strip():
                default_facts_text = txt
                default_facts_path = cand
                break

    # Transitive explicit-path facts references (`<path>#<key>`)
    scoped_texts: list[str] = []
    seen_explicit_facts: set[str] = set()
    scan_queue: list[str] = [draft_text]
    if default_facts_text:
        scan_queue.append(default_facts_text)
    while scan_queue:
        cur_text = scan_queue.pop(0)
        for match in _EXPLICIT_FACTS_PATH_REF_RE.finditer(cur_text):
            raw_ref_path = match.group(1).strip()
            if raw_ref_path.startswith("/"):
                continue
            norm_p = normalize_rel_path(raw_ref_path)
            if not norm_p or norm_p in seen_explicit_facts:
                continue
            seen_explicit_facts.add(norm_p)
            raw = await _fetch_and_export(norm_p, category="facts_scoped")
            if raw is not None:
                try:
                    txt = raw.decode("utf-8")
                except UnicodeDecodeError:
                    txt = ""
                if txt.strip():
                    scoped_texts.append(txt)
                    scan_queue.append(txt)

    combined_facts_parts = list(scoped_texts)
    if default_facts_text:
        combined_facts_parts.append(default_facts_text)
    combined_facts_text = "\n\n".join(combined_facts_parts) if combined_facts_parts else None

    # 3. Referenced model `.xlsx` files (for _load_referenced_model_cells & _check_unrecalculated_models)
    for model_path in extract_referenced_model_paths(draft_text, combined_facts_text):
        await _fetch_and_export(model_path, category="model")

    # 4. Evidence ref files from latest valid `thesis` knowledge document (for _load_evidence_ref_bodies)
    thesis_row = await latest_valid_version(ws_id, "thesis")
    thesis_doc = thesis_row.get("content") if isinstance(thesis_row, dict) else None
    for ev_path in extract_evidence_ref_paths(thesis_doc, draft_path=norm_draft):
        await _fetch_and_export(ev_path, category="evidence_ref")

    return {
        "ok": True,
        "workspace_id": ws_id,
        "owner_user_id": owner_user_id,
        "draft_path": norm_draft,
        "out_dir": str(out_root),
        "resolved_facts_path": default_facts_path,
        "exported_count": len(exported),
        "exported_files": sorted(exported.values(), key=lambda x: x["path"]),
        "missing_files": missing,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read-only export of workspace files needed by run_check_draft "
            "(draft, facts, referenced models, thesis evidence refs)."
        )
    )
    parser.add_argument(
        "--workspace-id", required=True, help="Production workspace UUID (read-only)."
    )
    parser.add_argument(
        "--draft-path",
        required=True,
        help="Workspace-relative draft markdown path (e.g. drafts/2026-10-01-memo.md).",
    )
    parser.add_argument(
        "--out",
        required=True,
        help="Local output directory that will mirror exported workspace files.",
    )
    parser.add_argument(
        "--facts-path",
        default=None,
        help="Optional explicit workspace-relative facts.md path (overrides auto-discovery).",
    )
    return parser


async def _run_cli(args: argparse.Namespace) -> int:
    _load_dotenv_if_present()
    pool = get_or_create_pool()
    await pool.open()
    try:
        summary = await export_workspace_for_check_draft(
            workspace_id=args.workspace_id,
            draft_path=args.draft_path,
            out_dir=args.out,
            facts_path=args.facts_path,
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    finally:
        await pool.close()


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    return asyncio.run(_run_cli(args))


if __name__ == "__main__":
    raise SystemExit(main())
