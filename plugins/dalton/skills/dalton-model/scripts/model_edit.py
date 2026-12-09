#!/usr/bin/env python3
"""Controlled in-place workbook editor with coord_map, pre-publish donor cache restore, and recalc (modeling v2 §5.1, §8.2, §8.4).

Usage:
    python3 model_edit.py apply \
        --baseline <base.xlsx> \
        --ticker <TICKER> \
        --plan <edit_plan.json> \
        [--out <candidate.xlsx>] \
        [--workspace-dir <dir>] \
        [--fingerprint <fingerprint.json>] \
        [--coord-map-out <coord_map.json>] \
        [--donor-out <pre_openpyxl.xlsx>] \
        [--spec-out <keep_cache_spec.json>] \
        [--expected-baseline-sha256 <64-hex>] \
        [--skip-recalc] [--recalc-timeout 120]

    python3 model_edit.py next-path --workspace-dir <dir> --ticker <TICKER> [--baseline <base.xlsx>] [--naming-mode single_company|sector_workbook]

Standalone script (stdlib + openpyxl + lxml only).
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import copy
from datetime import datetime, timezone
import errno
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
from typing import Any
import uuid
import zipfile

from lxml import etree
import openpyxl
from openpyxl.utils.cell import column_index_from_string, coordinate_from_string, get_column_letter

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import model_fingerprint  # noqa: E402
import model_readable  # noqa: E402
import model_style  # noqa: E402
import model_xlsx_hooks  # noqa: E402

_SML = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_XML = etree.XMLParser(resolve_entities=False, no_network=True)
_SINGLE_V_RE = re.compile(r"^([A-Za-z0-9._-]+)-model-v(\d+)\.xlsx$", re.IGNORECASE)
_GENERIC_V_RE = re.compile(r"^(.*?)([_\-.]?v)(\d+)(\.xlsx)$", re.IGNORECASE)
_DATE_SUFFIX_RE = re.compile(r"^(.*?[_\-.]?)(\d{4}-\d{2}-\d{2})(\.xlsx)$", re.IGNORECASE)
_GRIDCRAFT_WARNING_RE = re.compile(
    r"(?:warn|drop|skip|unsupported|extlst|x14|databar|conditional\s*format|extension)",
    re.IGNORECASE,
)


def find_gridcraft_cli() -> str | None:
    """Return path to ``gridcraft-cli`` when available on PATH, else ``None``."""
    return shutil.which("gridcraft-cli")


def _quote_sheet_a1(sheet: str, ref: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9_]+", sheet):
        return f"{sheet}!{ref}"
    escaped = sheet.replace("'", "''")
    return f"'{escaped}'!{ref}"


def _extract_gridcraft_warnings(stdout: str, stderr: str) -> list[str]:
    """Extract deduplicated non-actionable import/drop notices from gridcraft-cli output."""
    warnings: list[str] = []
    seen: set[str] = set()
    for stream_text in (stderr or "", stdout or ""):
        for raw_line in stream_text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("{") and line.endswith("}"):
                try:
                    parsed = json.loads(line)
                except Exception:
                    parsed = None
                if isinstance(parsed, dict):
                    for key in ("warnings", "import_warnings", "dropped_extensions", "skipped_extensions", "notices"):
                        items = parsed.get(key)
                        if isinstance(items, list):
                            for item in items:
                                msg = str(item).strip()
                                if msg and msg not in seen:
                                    seen.add(msg)
                                    warnings.append(msg)
                    continue
            if _GRIDCRAFT_WARNING_RE.search(line) and line not in seen:
                seen.add(line)
                warnings.append(line)
    return warnings


def _gridcraft_raw_cell_value(value: Any) -> Any:
    """Preserve native JSON types for ``range.setValues`` with ``parse: false``.

    Numbers stay JSON numbers, booleans stay JSON booleans, ``None`` stays ``null``,
    and strings stay literal text unless prefixed with ``=`` (formula), matching openpyxl.
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def _build_gridcraft_commands(
    *,
    cell_writes: list[tuple[str, str, Any]],
) -> list[dict[str, Any]]:
    """Build JSONL ``range.setValues`` command list for ``gridcraft-cli run --script``."""
    cmds: list[dict[str, Any]] = []
    for sh, coord, value in cell_writes:
        cmds.append(
            {
                "command": "range.setValues",
                "params": {
                    "range": _quote_sheet_a1(sh, coord),
                    "values": [[_gridcraft_raw_cell_value(value)]],
                    "parse": False,
                },
            }
        )
    return cmds


def run_gridcraft_script(
    gridcraft_bin: str,
    input_path: Path,
    output_path: Path,
    commands: list[dict[str, Any]],
    *,
    timeout: int = 120,
) -> dict[str, Any]:
    """Execute a JSONL script via ``gridcraft-cli run --script ... --out ...``."""
    script_path = output_path.with_name(f".{output_path.stem}.{os.getpid()}.{uuid.uuid4().hex[:6]}.jsonl")
    try:
        script_body = "\n".join(json.dumps(cmd, ensure_ascii=False) for cmd in commands) + ("\n" if commands else "")
        script_path.write_text(script_body, encoding="utf-8")
        proc = subprocess.run(
            [
                gridcraft_bin,
                "run",
                "--in",
                str(input_path),
                "--script",
                str(script_path),
                "--out",
                str(output_path),
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return {
            "returncode": int(proc.returncode),
            "stdout": proc.stdout or "",
            "stderr": proc.stderr or "",
            "warnings": _extract_gridcraft_warnings(proc.stdout or "", proc.stderr or ""),
        }
    finally:
        script_path.unlink(missing_ok=True)


def _locate_xlsx_script(name: str) -> Path:
    here = Path(__file__).resolve()
    candidates = [
        here.parents[2] / "xlsx" / "scripts" / name,
    ]
    if len(here.parents) > 4:
        candidates.append(
            here.parents[4] / "langalpha_deliverables" / "skills" / "xlsx" / "scripts" / name
        )
    for cand in candidates:
        if cand.is_file():
            return cand
    raise FileNotFoundError(f"Could not locate xlsx script {name} in {candidates}")


def _load_module(mod_name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Failed to load {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


def _safe_run_token(run_id: str | None) -> str:
    if not isinstance(run_id, str):
        return ""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", run_id.strip()).strip("._-")
    return cleaned[:48]


_MODELING_LOCK_REL = Path(".agents") / "modeling-lock.json"


def _is_resume_ancestor(ws_root: Path, holder_run_id: str, candidate_ancestor_id: str) -> bool:
    """Return True if ``candidate_ancestor_id`` is on ``holder_run_id``'s workspace resume chain."""
    threads_dir = ws_root / ".agents" / "threads"
    if not threads_dir.is_dir():
        return False
    start_dirs = [
        p
        for p in threads_dir.glob(f"*/workflows/{holder_run_id}")
        if p.is_dir() and p.resolve().is_relative_to(ws_root)
    ]
    visited: set[Path] = set()
    queue = list(start_dirs)
    hops = 0
    while queue and hops < 32:
        cur = queue.pop(0).resolve()
        if cur in visited or not cur.is_relative_to(ws_root):
            continue
        visited.add(cur)
        hops += 1
        next_dirs: list[str] = []
        for meta_name, rid_key in (("resume.json", "task_id"), ("status.json", "run_id")):
            mf = cur / meta_name
            if mf.is_file():
                try:
                    md = json.loads(mf.read_text(encoding="utf-8"))
                except Exception:
                    continue
                if isinstance(md, dict):
                    rid = str(md.get(rid_key) or "").strip()
                    if rid == candidate_ancestor_id:
                        return True
                    rfrom = str(md.get("resumed_from") or "").strip()
                    if rfrom:
                        next_dirs.append(rfrom)
        if cur.name == candidate_ancestor_id:
            return True
        jdir = cur / "journal"
        if jdir.is_dir():
            for jf in sorted(jdir.glob("*.json")):
                try:
                    jd = json.loads(jf.read_text(encoding="utf-8"))
                except Exception:
                    continue
                for ent in (jd.get("dispatches") or []) if isinstance(jd, dict) else []:
                    if isinstance(ent, dict):
                        rfrom = str(ent.get("resumed_from") or "").strip()
                        if rfrom:
                            next_dirs.append(rfrom)
                            break
        for rel in next_dirs:
            nxt = Path(rel)
            if not nxt.is_absolute():
                nxt = ws_root / nxt
            try:
                nxt_res = nxt.resolve()
            except OSError:
                continue
            if nxt_res.is_dir() and nxt_res.is_relative_to(ws_root):
                if nxt_res.name == candidate_ancestor_id:
                    return True
                if nxt_res not in visited:
                    queue.append(nxt_res)
    return False


def _now() -> float:
    """Wall-clock time source for modeling lock verification (overrideable in tests)."""
    return time.time()


def verify_modeling_lock_ownership(
    workspace_root: Path,
    run_id: str | None,
    *,
    now: float | None = None,
    allow_ancestor_run_id: bool = False,
) -> None:
    """Re-verify workspace modeling lock ownership immediately before publishing a model.

    When ``<workspace_root>/.agents/modeling-lock.json`` exists:
    - If ``run_id`` is provided, the lock must be ``status == "locked"``, owned by
      ``run_id`` (or a resumed descendant when ``allow_ancestor_run_id=True``),
      and unexpired; otherwise raises ``ValueError`` refusing the write.
    - If ``run_id`` is omitted (manual invocation), an active unexpired workflow
      lock also refuses the write.
    When no lock file exists (standalone/manual workspace), returns cleanly.
    """
    ws_root = Path(workspace_root).expanduser().resolve()
    lock_file = ws_root / _MODELING_LOCK_REL
    if not lock_file.exists():
        return
    cur_now = float(_now()) if now is None else float(now)
    try:
        doc = json.loads(lock_file.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(
            f"Refusing model publish: workspace modeling lock {lock_file} is unreadable ({type(exc).__name__})"
        ) from exc
    if not isinstance(doc, dict):
        raise ValueError(
            f"Refusing model publish: workspace modeling lock {lock_file} is invalid"
        )

    status = str(doc.get("status") or "").strip()
    holder = str(doc.get("run_id") or "").strip()
    expires_at = doc.get("expires_at")
    expired = (
        isinstance(expires_at, (int, float))
        and not isinstance(expires_at, bool)
        and cur_now >= float(expires_at)
    )

    want_run_id = str(run_id or "").strip()
    if want_run_id:
        if status != "locked":
            raise ValueError(
                f"Refusing model publish for run {want_run_id}: modeling lock is not held "
                f"(status={status!r}, holder={holder!r})"
            )
        if expired:
            raise ValueError(
                f"Refusing model publish for run {want_run_id}: modeling lock lease expired"
            )
        if holder != want_run_id:
            if not (
                allow_ancestor_run_id
                and holder
                and _is_resume_ancestor(ws_root, holder, want_run_id)
            ):
                raise ValueError(
                    f"Refusing model publish for run {want_run_id}: modeling lock is held by another run ({holder!r})"
                )
        return

    if status == "locked" and not expired:
        raise ValueError(
            f"Refusing model publish without --run-id while modeling lock is held by run {holder!r}"
        )


def publish_receipt_path(model_path: str | Path) -> Path:
    """Return canonical sidecar publish receipt path beside ``model_path``."""
    mp = Path(model_path).expanduser().resolve()
    return mp.with_name(f".{mp.stem}.publish-receipt.json")


def _filter_existing_temp_files(
    ws_root: Path,
    raw_temps: list[Any] | tuple[Any, ...] | None,
) -> list[str]:
    """Return deduplicated ``temp_files`` entries that still exist on disk (without following symlinks)."""
    if not raw_temps:
        return []
    kept: list[str] = []
    seen: set[str] = set()
    for raw_t in raw_temps:
        raw_p = raw_t.get("path") if isinstance(raw_t, dict) else raw_t
        if not isinstance(raw_p, str):
            continue
        p_str = raw_p.strip()
        if not p_str or "\x00" in p_str or p_str in seen:
            continue
        cand_raw = Path(p_str)
        if ".." in cand_raw.parts:
            continue
        orig_path = cand_raw if cand_raw.is_absolute() else (ws_root / cand_raw)
        if os.path.lexists(orig_path):
            seen.add(p_str)
            kept.append(p_str)
    return kept


def _prune_receipt_temp_files_on_disk(
    rcpt: Path,
    ws_root: Path,
) -> list[str]:
    """Rewrite publish receipt ``temp_files`` atomically so it lists ONLY files still on disk."""
    try:
        rcpt_st = os.lstat(rcpt)
    except OSError:
        return []
    if stat.S_ISLNK(rcpt_st.st_mode) or not stat.S_ISREG(rcpt_st.st_mode):
        return []
    try:
        rdoc = json.loads(rcpt.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(rdoc, dict):
        return []
    raw_temps = rdoc.get("temp_files")
    if not isinstance(raw_temps, list):
        return []
    remaining = _filter_existing_temp_files(ws_root, raw_temps)
    if remaining == raw_temps and remaining:
        return remaining
    updated = dict(rdoc)
    if remaining:
        updated["temp_files"] = remaining
    else:
        updated.pop("temp_files", None)
    tmp = rcpt.with_name(f".{rcpt.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.prune.tmp")
    tmp.write_text(json.dumps(updated, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, rcpt)
    return remaining


def _write_publish_receipt(
    *,
    model_path: Path,
    workspace_root: Path,
    model_sha256: str,
    run_id: str | None,
    ticker: str,
    mode: str,
    in_place: bool,
    edit_uid: str,
    coord_map_path: Path | None = None,
    coord_map_sha256: str | None = None,
    temp_files: list[str] | None = None,
) -> Path:
    """Atomically write publish receipt binding ``run_id``, output path, SHA-256, and ``coord_map.json``."""
    mp = Path(model_path).expanduser().resolve()
    ws_root = Path(workspace_root).expanduser().resolve()
    try:
        rel_cand = mp.relative_to(ws_root).as_posix()
    except ValueError:
        rel_cand = mp.name
    rcpt = publish_receipt_path(mp)
    doc: dict[str, Any] = {
        "schema_version": 1,
        "run_id": run_id,
        "candidate_path": rel_cand,
        "candidate_abs_path": str(mp),
        "candidate_sha256": str(model_sha256).strip().lower(),
        "ticker": ticker.strip().upper(),
        "mode": mode,
        "in_place": bool(in_place),
    }
    if coord_map_path is not None:
        cm_abs = Path(coord_map_path).expanduser().resolve()
        try:
            cm_rel = cm_abs.relative_to(ws_root).as_posix()
        except ValueError:
            cm_rel = cm_abs.name
        doc["coord_map_path"] = cm_rel
        doc["coord_map_abs_path"] = str(cm_abs)
    if coord_map_sha256:
        doc["coord_map_sha256"] = str(coord_map_sha256).strip().lower()
    merged_temps: list[str] = []
    if rcpt.is_file():
        try:
            prev_doc = json.loads(rcpt.read_text(encoding="utf-8"))
        except Exception:
            prev_doc = None
        if isinstance(prev_doc, dict) and _norm_opt_run_id(prev_doc.get("run_id")) == _norm_opt_run_id(run_id):
            for prev_t in prev_doc.get("temp_files") or ():
                if isinstance(prev_t, str) and prev_t.strip():
                    merged_temps.append(prev_t.strip())
    if temp_files:
        for t in temp_files:
            if str(t).strip():
                merged_temps.append(str(t).strip())
    existing_temps = _filter_existing_temp_files(ws_root, merged_temps)
    if existing_temps:
        doc["temp_files"] = existing_temps
    tmp = rcpt.with_name(f".{rcpt.name}.{edit_uid}.tmp")
    tmp.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, rcpt)
    return rcpt


def _stage_pending_transition_on_receipt(
    *,
    pub_rcpt: Path,
    op: str,
    pre_model_sha256: str,
    post_model_sha256: str,
    pre_coord_map_sha256: str | None,
    post_coord_map_sha256: str | None,
    transition_receipt_path: Path | None,
    edit_uid: str,
    staged_coord_map_path: Path | None = None,
    staged_model_path: Path | None = None,
    workspace_root: Path | None = None,
) -> None:
    """Atomically stage ``pending_transition`` on an existing publish receipt BEFORE swapping files."""
    if not pub_rcpt.is_file():
        return
    try:
        doc = json.loads(pub_rcpt.read_text(encoding="utf-8"))
    except Exception:
        return
    if not isinstance(doc, dict):
        return
    ws_resolved = workspace_root.expanduser().resolve() if workspace_root is not None else None

    def _rel_and_abs(p: Path | None) -> tuple[str | None, str | None]:
        if p is None:
            return None, None
        abs_p = p.expanduser().resolve()
        if ws_resolved is not None:
            try:
                return abs_p.relative_to(ws_resolved).as_posix(), str(abs_p)
            except ValueError:
                pass
        return str(abs_p), str(abs_p)

    scm_rel, scm_abs = _rel_and_abs(staged_coord_map_path)
    smod_rel, smod_abs = _rel_and_abs(staged_model_path)
    pt_doc: dict[str, Any] = {
        "op": str(op or "publish"),
        "pre_model_sha256": str(pre_model_sha256).strip().lower(),
        "post_model_sha256": str(post_model_sha256).strip().lower(),
        "pre_coord_map_sha256": (
            str(pre_coord_map_sha256).strip().lower() if pre_coord_map_sha256 else None
        ),
        "post_coord_map_sha256": (
            str(post_coord_map_sha256).strip().lower() if post_coord_map_sha256 else None
        ),
        "transition_receipt_path": (
            str(transition_receipt_path) if transition_receipt_path is not None else None
        ),
    }
    if scm_rel is not None:
        pt_doc["staged_coord_map_path"] = scm_rel
        pt_doc["staged_coord_map_abs_path"] = scm_abs
    if smod_rel is not None:
        pt_doc["staged_model_path"] = smod_rel
        pt_doc["staged_model_abs_path"] = smod_abs
    doc["pending_transition"] = pt_doc
    tmp = pub_rcpt.with_name(f".{pub_rcpt.name}.{edit_uid}.pre.tmp")
    tmp.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, pub_rcpt)


def recover_pending_transition(
    model_path: str | Path,
    *,
    coord_map_path: str | Path | None = None,
    workspace_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Deterministically recover an interrupted ``(workbook, coord_map.json, publish-receipt)`` swap.

    Handles every replacement boundary cleanly without risking split pairs:
    - Boundary 1 (interrupted after staging, before replacing ``cand``): formal ``(pre_m, pre_cm)``
      is intact on disk -> clears ``pending_transition`` and unlinks unused staged temp files.
    - Boundary 2 (interrupted after replacing ``cand`` -> ``post_m``, before replacing ``coord_map``):
      verifies the pre-written ``staged_coord_map_path`` matches ``post_cm``, ``post_m``, and
      ``run_id``, atomically replaces ``coord_map.json``, and commits ``publish-receipt``.
    - Boundary 3 (interrupted after replacing both ``cand`` and ``coord_map``, before committing
      ``publish-receipt``): verifies ``(post_m, post_cm)`` on disk and commits ``publish-receipt``.
    """
    cand = Path(model_path).expanduser().resolve()
    ws_root = Path(workspace_dir).expanduser().resolve() if workspace_dir is not None else None
    pub_rcpt = publish_receipt_path(cand)
    if not pub_rcpt.is_file():
        return {"status": "noop", "recovered": False, "reason": "no_publish_receipt"}
    try:
        rdoc = json.loads(pub_rcpt.read_text(encoding="utf-8"))
    except Exception:
        return {"status": "unrecoverable", "recovered": False, "reason": "unreadable_publish_receipt"}
    if not isinstance(rdoc, dict):
        return {"status": "unrecoverable", "recovered": False, "reason": "invalid_publish_receipt"}
    pt = rdoc.get("pending_transition")
    if not isinstance(pt, dict):
        return {"status": "noop", "recovered": False, "reason": "no_pending_transition"}

    def _resolve_ws_path(raw: Any, raw_abs: Any = None) -> Path | None:
        for val in (raw, raw_abs):
            if not isinstance(val, str) or not val.strip():
                continue
            p = Path(val.strip()).expanduser()
            resolved = p.resolve() if p.is_absolute() else (
                (ws_root / p).resolve() if ws_root is not None else p.resolve()
            )
            if ws_root is not None and not resolved.is_relative_to(ws_root):
                continue
            return resolved
        return None

    def _is_symlink_raw(raw: Any, raw_abs: Any = None) -> bool:
        for val in (raw, raw_abs):
            if not isinstance(val, str) or not val.strip():
                continue
            p = Path(val.strip()).expanduser()
            cand_raw = p if p.is_absolute() else ((ws_root / p) if ws_root is not None else p)
            if cand_raw.is_symlink():
                return True
        return False

    cm_p: Path | None = None
    if coord_map_path is not None:
        cm_raw = Path(coord_map_path).expanduser()
        if cm_raw.is_symlink():
            return {"status": "unrecoverable", "recovered": False, "reason": "coord_map_is_symlink"}
        cm_p = cm_raw.resolve() if cm_raw.is_absolute() else (
            (ws_root / cm_raw).resolve() if ws_root is not None else cm_raw.resolve()
        )
        if ws_root is not None and not cm_p.is_relative_to(ws_root):
            return {"status": "unrecoverable", "recovered": False, "reason": "coord_map_outside_workspace"}
    else:
        if _is_symlink_raw(rdoc.get("coord_map_path"), rdoc.get("coord_map_abs_path")):
            return {"status": "unrecoverable", "recovered": False, "reason": "coord_map_is_symlink"}
        cm_p = _resolve_ws_path(rdoc.get("coord_map_path"), rdoc.get("coord_map_abs_path"))

    if not cand.is_file():
        return {"status": "unrecoverable", "recovered": False, "reason": "candidate_missing"}

    r_sha = str(rdoc.get("candidate_sha256") or "").strip().lower()
    r_cm_sha = str(rdoc.get("coord_map_sha256") or "").strip().lower()
    rcpt_rid = _norm_opt_run_id(rdoc.get("run_id"))
    pre_m = str(pt.get("pre_model_sha256") or "").strip().lower()
    post_m = str(pt.get("post_model_sha256") or "").strip().lower()
    pre_cm = str(pt.get("pre_coord_map_sha256") or "").strip().lower()
    post_cm = str(pt.get("post_coord_map_sha256") or "").strip().lower()

    if not pre_m or not post_m or pre_m != r_sha:
        return {"status": "unrecoverable", "recovered": False, "reason": "pending_transition_pre_model_mismatch"}
    if cm_p is not None and (not pre_cm or not post_cm or pre_cm != r_cm_sha):
        return {"status": "unrecoverable", "recovered": False, "reason": "pending_transition_pre_cm_mismatch"}

    if ws_root is not None:
        verify_modeling_lock_ownership(ws_root, rcpt_rid, allow_ancestor_run_id=True)

    disk_m_sha = model_fingerprint.file_sha256(cand).lower()
    disk_cm_sha = (
        model_fingerprint.file_sha256(cm_p).lower()
        if (cm_p is not None and cm_p.is_file())
        else None
    )

    staged_cm_is_sym = _is_symlink_raw(pt.get("staged_coord_map_path"), pt.get("staged_coord_map_abs_path"))
    staged_cm_p = None if staged_cm_is_sym else _resolve_ws_path(
        pt.get("staged_coord_map_path"), pt.get("staged_coord_map_abs_path")
    )
    staged_mod_is_sym = _is_symlink_raw(pt.get("staged_model_path"), pt.get("staged_model_abs_path"))
    staged_mod_p = None if staged_mod_is_sym else _resolve_ws_path(
        pt.get("staged_model_path"), pt.get("staged_model_abs_path")
    )

    def _commit_rcpt(new_m_sha: str, new_cm_sha: str | None) -> None:
        updated = dict(rdoc)
        updated["candidate_sha256"] = new_m_sha
        if new_cm_sha:
            updated["coord_map_sha256"] = new_cm_sha
        updated.pop("pending_transition", None)
        tmp_r = pub_rcpt.with_name(f".{pub_rcpt.name}.recover.{os.getpid()}.tmp")
        tmp_r.write_text(json.dumps(updated, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp_r, pub_rcpt)

    def _cleanup_staged(p: Path | None) -> None:
        if p is None or not p.is_file():
            return
        if p == cand or (cm_p is not None and p == cm_p):
            return
        if not p.name.endswith(".tmp"):
            return
        try:
            p.unlink(missing_ok=True)
        except OSError:
            pass

    # Boundary 1: interrupted BEFORE replacing cand (formal pre pair is completely intact on disk)
    if disk_m_sha == pre_m and (cm_p is None or disk_cm_sha == pre_cm):
        _commit_rcpt(pre_m, pre_cm if cm_p is not None else None)
        _cleanup_staged(staged_cm_p)
        _cleanup_staged(staged_mod_p)
        return {
            "status": "recovered_pre",
            "recovered": True,
            "model_sha256": pre_m,
            "coord_map_sha256": pre_cm if cm_p is not None else None,
        }

    # Boundary 3: interrupted AFTER replacing BOTH cand and coord_map, BEFORE committing receipt
    if disk_m_sha == post_m and (cm_p is None or disk_cm_sha == post_cm):
        if cm_p is not None:
            try:
                cm_doc = json.loads(cm_p.read_text(encoding="utf-8"))
            except Exception:
                return {"status": "unrecoverable", "recovered": False, "reason": "post_coord_map_unreadable"}
            if (
                not isinstance(cm_doc, dict)
                or str(cm_doc.get("candidate_sha256") or "").strip().lower() != post_m
                or _norm_opt_run_id(cm_doc.get("run_id")) != rcpt_rid
            ):
                return {"status": "unrecoverable", "recovered": False, "reason": "post_coord_map_meta_mismatch"}
        _commit_rcpt(post_m, post_cm if cm_p is not None else None)
        _cleanup_staged(staged_cm_p)
        _cleanup_staged(staged_mod_p)
        return {
            "status": "committed_post",
            "recovered": True,
            "model_sha256": post_m,
            "coord_map_sha256": post_cm if cm_p is not None else None,
        }

    # Boundary 2: interrupted AFTER replacing cand -> post_m, BEFORE replacing coord_map -> post_cm
    if disk_m_sha == post_m and cm_p is not None and disk_cm_sha == pre_cm:
        if staged_cm_p is None or not staged_cm_p.is_file():
            return {"status": "unrecoverable", "recovered": False, "reason": "missing_staged_coord_map"}
        staged_cm_sha = model_fingerprint.file_sha256(staged_cm_p).lower()
        if staged_cm_sha != post_cm:
            return {"status": "unrecoverable", "recovered": False, "reason": "staged_coord_map_sha_mismatch"}
        try:
            scm_doc = json.loads(staged_cm_p.read_text(encoding="utf-8"))
        except Exception:
            return {"status": "unrecoverable", "recovered": False, "reason": "staged_coord_map_unreadable"}
        if (
            not isinstance(scm_doc, dict)
            or str(scm_doc.get("candidate_sha256") or "").strip().lower() != post_m
            or _norm_opt_run_id(scm_doc.get("run_id")) != rcpt_rid
        ):
            return {"status": "unrecoverable", "recovered": False, "reason": "staged_coord_map_meta_mismatch"}
        os.replace(staged_cm_p, cm_p)
        _commit_rcpt(post_m, post_cm)
        _cleanup_staged(staged_mod_p)
        return {
            "status": "recovered_post",
            "recovered": True,
            "model_sha256": post_m,
            "coord_map_sha256": post_cm,
        }

    return {
        "status": "unrecoverable",
        "recovered": False,
        "reason": "disk_state_matches_neither_pre_nor_post",
    }


def _resolve_and_validate_output_path(
    *,
    output_path: str | Path | None,
    workspace_dir: str | Path | None,
    base: Path,
    ticker: str,
    naming_mode: str,
    in_place: bool,
    staging: bool = False,
) -> tuple[Path, Path, Path]:
    """Resolve ``cand`` and verify its real path resides under ``<workspace>/model/``
    (or under ``<workspace>/research/.../model_dump/`` when ``staging=True``)."""
    if workspace_dir is None or not str(workspace_dir).strip():
        raise ValueError(
            "Refusing edit without explicit --workspace-dir: workspace root is required to restrict output under <workspace>/model/"
        )
    ws_root = Path(workspace_dir).expanduser().resolve()
    if staging:
        if output_path is None or not str(output_path).strip():
            raise ValueError("Refusing --staging edit without explicit --out under <workspace>/research/.../model_dump/")
        raw_res_dir = ws_root / "research"
        if raw_res_dir.is_symlink():
            raise ValueError(f"Refusing symlink workspace research/ directory: {raw_res_dir}")
        p_out = Path(output_path).expanduser()
        if p_out.is_absolute():
            raw_cand = p_out
            cand = p_out.resolve()
        else:
            cand_cwd = p_out.resolve()
            if cand_cwd.is_relative_to(ws_root):
                raw_cand = p_out
                cand = cand_cwd
            else:
                raw_cand = ws_root / p_out
                cand = raw_cand.resolve()
        if raw_cand.is_symlink():
            raise ValueError(f"Refusing to overwrite symlink staging path: {raw_cand}")
        if cand.suffix.lower() != ".xlsx":
            raise ValueError(f"Refusing non-.xlsx staging output path: {cand}")
        res_root = raw_res_dir.resolve()
        if not cand.is_relative_to(res_root) or not cand.is_relative_to(ws_root):
            raise ValueError(
                f"Refusing --staging output path outside workspace research/: {cand} (expected under {res_root}/.../model_dump/)"
            )
        rel_parts = cand.relative_to(res_root).parts
        if "model_dump" not in rel_parts[:-1]:
            raise ValueError(
                f"Refusing --staging output path outside model_dump/: {cand} (expected under <research_dir>/model_dump/)"
            )
        return cand, ws_root, cand.parent
    raw_model_dir = ws_root / "model"
    if raw_model_dir.is_symlink():
        raise ValueError(f"Refusing symlink workspace model/ directory: {raw_model_dir}")
    model_root = raw_model_dir.resolve()
    if model_root != ws_root / "model" or not model_root.is_relative_to(ws_root):
        raise ValueError(
            f"Refusing workspace model/ directory outside workspace root: {model_root} (expected under {ws_root})"
        )

    if output_path is not None:
        p_out = Path(output_path).expanduser()
        if p_out.is_absolute():
            raw_cand = p_out
            cand = p_out.resolve()
        else:
            cand_cwd = p_out.resolve()
            if cand_cwd.is_relative_to(ws_root):
                raw_cand = p_out
                cand = cand_cwd
            else:
                raw_cand = ws_root / p_out
                cand = raw_cand.resolve()
        if raw_cand.is_symlink():
            raise ValueError(f"Refusing to overwrite symlink output path: {raw_cand}")
    elif in_place:
        if base.is_symlink():
            raise ValueError(f"Refusing to overwrite symlink output path: {base}")
        cand = base
    else:
        cand = next_model_output_path(
            ws_root,
            ticker,
            baseline_path=base,
            naming_mode=naming_mode,
        ).resolve()

    if cand.suffix.lower() != ".xlsx":
        raise ValueError(f"Refusing non-.xlsx output path: {cand}")
    if cand == model_root or not cand.is_relative_to(model_root) or not cand.is_relative_to(ws_root):
        raise ValueError(
            f"Refusing output path outside workspace model/: {cand} (expected under {model_root})"
        )

    return cand, ws_root, model_root


def _atomic_publish_workbook(
    src: Path,
    dst: Path,
    *,
    in_place: bool,
    workspace_root: Path | None = None,
    model_root: Path | None = None,
    expected_in_place_sha256: str | None = None,
) -> None:
    """Publish staged workbook ``src`` to ``dst``.

    When ``in_place`` is False, atomically refuses to overwrite any existing
    file (including a concurrent writer or symlink) via ``os.link`` +
    ``os.unlink`` (with ``O_CREAT | O_EXCL`` fallback when hard links are
    unsupported by the filesystem). When ``in_place`` is True, verifies ``dst``
    is a non-symlink regular file matching ``expected_in_place_sha256`` before
    swapping.
    """
    if workspace_root is not None and (workspace_root / "model").is_symlink():
        src.unlink(missing_ok=True)
        raise ValueError(f"Refusing symlink workspace model/ directory: {workspace_root / 'model'}")
    real_parent = dst.parent.resolve()
    real_dst = real_parent / dst.name
    if model_root is not None and (
        real_dst == model_root
        or not real_dst.is_relative_to(model_root)
        or (workspace_root is not None and not real_dst.is_relative_to(workspace_root))
    ):
        src.unlink(missing_ok=True)
        raise ValueError(
            f"Refusing output path outside workspace model/: {real_dst} (expected under {model_root})"
        )
    if in_place:
        if dst.is_symlink() or not dst.is_file():
            src.unlink(missing_ok=True)
            raise ValueError(f"Refusing --in-place overwrite on missing or symlink target: {dst}")
        if not expected_in_place_sha256:
            src.unlink(missing_ok=True)
            raise ValueError("Refusing --in-place publish without verified target sha256")
        live_sha = model_fingerprint.file_sha256(dst)
        if live_sha != expected_in_place_sha256.strip().lower():
            src.unlink(missing_ok=True)
            raise ValueError(
                f"Refusing --in-place overwrite: target sha256 changed before publish (expected {expected_in_place_sha256}, got {live_sha})"
            )
        os.replace(src, dst)
        return
    try:
        os.link(src, dst)
    except FileExistsError as exc:
        src.unlink(missing_ok=True)
        raise ValueError(f"Refusing to overwrite existing model version: {dst}") from exc
    except OSError as exc:
        if exc.errno not in (errno.EPERM, errno.EXDEV, errno.ENOTSUP, errno.EOPNOTSUPP):
            raise
        try:
            fd = os.open(str(dst), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError as fe:
            src.unlink(missing_ok=True)
            raise ValueError(f"Refusing to overwrite existing model version: {dst}") from fe
        try:
            with os.fdopen(fd, "wb") as fout, src.open("rb") as fin:
                shutil.copyfileobj(fin, fout)
        except Exception:
            dst.unlink(missing_ok=True)
            raise
        src.unlink(missing_ok=True)
    else:
        src.unlink(missing_ok=True)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def record_candidate_transition(
    *,
    coord_map_path: Path,
    model_path: Path,
    op: str,
    pre_model_sha256: str,
    post_model_sha256: str,
    pre_coord_map_sha256: str | None,
    post_coord_map_sha256: str | None,
) -> Path:
    """Atomically record a pre->post publish transition for ``model_path`` and
    ``coord_map_path`` into ``<coord_map_dir>/consensus-snapshot-receipt.json``.

    Called BEFORE ``os.replace`` swaps the target workbook/coord_map on disk so
    there is no crash window between file publish and receipt persistence, and
    chains across ``write-snapshot`` plus subsequent ``--in-place`` rework and
    recalc publishes so workflow resume always recovers the reworked candidate
    without rebuilding from baseline or bumping the model version."""
    cp = Path(coord_map_path).expanduser().resolve()
    mp = Path(model_path).expanduser().resolve()
    cp.parent.mkdir(parents=True, exist_ok=True)
    receipt_path = cp.parent / "consensus-snapshot-receipt.json"

    transitions: list[dict[str, Any]] = []
    if receipt_path.is_file():
        try:
            prev = json.loads(receipt_path.read_text(encoding="utf-8"))
        except Exception:
            prev = None
        if isinstance(prev, dict) and str(prev.get("model_name") or "").strip() == mp.name:
            prev_trs = prev.get("transitions")
            if isinstance(prev_trs, list) and prev_trs:
                valid_prev = [t for t in prev_trs if isinstance(t, dict)]
            elif prev.get("pre_snapshot_model_sha256") and prev.get("post_snapshot_model_sha256"):
                valid_prev = [
                    {
                        "op": "write_snapshot",
                        "pre_model_sha256": prev.get("pre_snapshot_model_sha256"),
                        "post_model_sha256": prev.get("post_snapshot_model_sha256"),
                        "pre_coord_map_sha256": prev.get("pre_snapshot_coord_map_sha256"),
                        "post_coord_map_sha256": prev.get("post_snapshot_coord_map_sha256"),
                    }
                ]
            else:
                valid_prev = []
            if valid_prev:
                known_posts = {
                    str(t.get("post_model_sha256") or "") for t in valid_prev
                } | {str(t.get("pre_model_sha256") or "") for t in valid_prev}
                if pre_model_sha256 in known_posts:
                    transitions = valid_prev

    new_tr = {
        "op": str(op or "publish"),
        "pre_model_sha256": pre_model_sha256,
        "post_model_sha256": post_model_sha256,
        "pre_coord_map_sha256": pre_coord_map_sha256,
        "post_coord_map_sha256": post_coord_map_sha256,
    }
    if not transitions or transitions[-1] != new_tr:
        transitions.append(new_tr)

    first = transitions[0]
    last = transitions[-1]
    receipt_doc = {
        "schema_version": 2,
        "model_path": str(mp),
        "model_name": mp.name,
        "pre_snapshot_model_sha256": first.get("pre_model_sha256"),
        "post_snapshot_model_sha256": last.get("post_model_sha256"),
        "coord_map_path": str(cp),
        "pre_snapshot_coord_map_sha256": first.get("pre_coord_map_sha256"),
        "post_snapshot_coord_map_sha256": last.get("post_coord_map_sha256"),
        "transitions": transitions,
    }
    tmp_rcpt = receipt_path.with_name(f".{receipt_path.name}.{os.getpid()}.tmp")
    tmp_rcpt.write_text(json.dumps(receipt_doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp_rcpt, receipt_path)
    return receipt_path


# ---------------------------------------------------------------------------
# 1. Version-chain output path generator (§3.1 & Core Rule 4)
# ---------------------------------------------------------------------------


def next_model_output_path(
    workspace_dir: str | Path,
    ticker: str,
    *,
    baseline_path: str | Path | None = None,
    naming_mode: str = "auto",
) -> Path:
    """Compute next non-overwriting output path under ``<workspace_dir>/model/``."""
    ws_dir = Path(workspace_dir).expanduser().resolve()
    model_dir = ws_dir / "model"
    if model_dir.is_symlink():
        raise ValueError(f"Refusing symlink workspace model/ directory: {model_dir}")
    model_dir.mkdir(parents=True, exist_ok=True)
    if model_dir.resolve() != model_dir or not model_dir.resolve().is_relative_to(ws_dir):
        raise ValueError(
            f"Refusing workspace model/ directory outside workspace root: {model_dir.resolve()} (expected under {ws_dir})"
        )
    tk = ticker.strip().upper()

    resolved_mode = naming_mode
    base_p = Path(baseline_path).expanduser().resolve() if baseline_path else None
    if resolved_mode == "auto":
        if base_p is not None and not _SINGLE_V_RE.match(base_p.name):
            resolved_mode = "sector_workbook"
        else:
            resolved_mode = "single_company"

    if resolved_mode == "single_company":
        max_v = 0
        for p in model_dir.glob(f"{tk}-model-v*.xlsx"):
            m = _SINGLE_V_RE.match(p.name)
            if m and m.group(1).upper() == tk:
                max_v = max(max_v, int(m.group(2)))
        if base_p is not None:
            m = _SINGLE_V_RE.match(base_p.name)
            if m and m.group(1).upper() == tk:
                max_v = max(max_v, int(m.group(2)))
        return model_dir / f"{tk}-model-v{max_v + 1:02d}.xlsx"

    # Sector multi-company workbook: preserve original filename stem and increment version
    if base_p is None:
        return model_dir / f"{tk}-model-v01.xlsx"

    m_ver = _GENERIC_V_RE.match(base_p.name)
    if m_ver:
        prefix, sep_v, num_str, ext = m_ver.groups()
        width = max(2, len(num_str))
        cur_max = int(num_str)
        for p in model_dir.glob(f"{prefix}*{ext}"):
            mp = _GENERIC_V_RE.match(p.name)
            if mp and mp.group(1) == prefix:
                cur_max = max(cur_max, int(mp.group(3)))
        return model_dir / f"{prefix}{sep_v}{cur_max + 1:0{width}d}{ext}"

    stem = base_p.stem
    ext = base_p.suffix or ".xlsx"
    cur_max = 1
    for p in model_dir.glob(f"{stem}_v*{ext}"):
        mp = _GENERIC_V_RE.match(p.name)
        if mp and mp.group(1) == stem:
            cur_max = max(cur_max, int(mp.group(3)))
    return model_dir / f"{stem}_v{cur_max + 1:02d}{ext}"


# ---------------------------------------------------------------------------
# 2. Deterministic coordinate mapping (§5.1 & §8.3)
# ---------------------------------------------------------------------------


def _parse_op_col_index(raw_at: Any) -> int | None:
    """Parse an edit-plan column ``at`` specifier (Excel letters like ``"T"`` or 1-based int)."""
    if raw_at is None or isinstance(raw_at, bool):
        return None
    if isinstance(raw_at, int):
        return raw_at if raw_at >= 1 else None
    s = str(raw_at).strip()
    if not s:
        return None
    if s.isdigit():
        v = int(s)
        return v if v >= 1 else None
    if re.fullmatch(r"[A-Za-z]{1,3}", s):
        return int(column_index_from_string(s.upper()))
    return None


def _parse_op_row_index(raw_at: Any) -> int | None:
    """Parse an edit-plan row ``at`` specifier (1-based int or digit string)."""
    if raw_at is None or isinstance(raw_at, bool):
        return None
    if isinstance(raw_at, int):
        return raw_at if raw_at >= 1 else None
    s = str(raw_at).strip()
    if s.isdigit():
        v = int(s)
        return v if v >= 1 else None
    return None


def map_coord(
    coord_map: dict[str, Any] | list[dict[str, Any]],
    sheet: str,
    old_row: int,
    old_col: int,
) -> tuple[int, int] | None:
    """Deterministically map ``(old_row, old_col)`` through ordered structural ``ops``."""
    ops = coord_map.get("ops", []) if isinstance(coord_map, dict) else list(coord_map)
    r, c = int(old_row), int(old_col)
    for op in ops:
        if not isinstance(op, dict) or op.get("sheet") != sheet:
            continue
        kind = str(op.get("op") or "").strip().lower()
        count = int(op.get("count", 1))
        if count <= 0:
            continue
        if kind in ("insert_columns", "insert_cols"):
            at_col = _parse_op_col_index(op.get("at"))
            if at_col is None:
                continue
            if c >= at_col:
                c += count
        elif kind in ("delete_columns", "delete_cols"):
            at_col = _parse_op_col_index(op.get("at"))
            if at_col is None:
                continue
            if at_col <= c < at_col + count:
                return None
            if c >= at_col + count:
                c -= count
        elif kind == "insert_rows":
            at_row = _parse_op_row_index(op.get("at"))
            if at_row is None:
                continue
            if r >= at_row:
                r += count
        elif kind == "delete_rows":
            at_row = _parse_op_row_index(op.get("at"))
            if at_row is None:
                continue
            if at_row <= r < at_row + count:
                return None
            if r >= at_row + count:
                r -= count
    return r, c


def unmap_coord(
    coord_map: dict[str, Any] | list[dict[str, Any]],
    sheet: str,
    new_row: int,
    new_col: int,
) -> tuple[int, int] | None:
    """Invert ``map_coord`` through ``ops`` to locate the baseline ``(old_row, old_col)``.

    Returns ``None`` when ``(new_row, new_col)`` sits inside a newly inserted row/column range.
    """
    ops = coord_map.get("ops", []) if isinstance(coord_map, dict) else list(coord_map)
    r, c = int(new_row), int(new_col)
    for op in reversed(ops or ()):
        if not isinstance(op, dict) or op.get("sheet") != sheet:
            continue
        kind = str(op.get("op") or "").strip().lower()
        try:
            count = int(op.get("count", 1))
        except (TypeError, ValueError):
            continue
        if count <= 0:
            continue
        if kind in ("insert_columns", "insert_cols"):
            at_col = _parse_op_col_index(op.get("at"))
            if at_col is None:
                continue
            if at_col <= c < at_col + count:
                return None
            if c >= at_col + count:
                c -= count
        elif kind in ("delete_columns", "delete_cols"):
            at_col = _parse_op_col_index(op.get("at"))
            if at_col is None:
                continue
            if c >= at_col:
                c += count
        elif kind == "insert_rows":
            at_row = _parse_op_row_index(op.get("at"))
            if at_row is None:
                continue
            if at_row <= r < at_row + count:
                return None
            if r >= at_row + count:
                r -= count
        elif kind == "delete_rows":
            at_row = _parse_op_row_index(op.get("at"))
            if at_row is None:
                continue
            if r >= at_row:
                r += count
    return (r, c) if (r >= 1 and c >= 1) else None


def map_coord_str(coord_map: dict[str, Any], sheet: str, old_coord: str) -> str | None:
    col_s, row_i = coordinate_from_string(old_coord.upper())
    mapped = map_coord(coord_map, sheet, row_i, column_index_from_string(col_s))
    if mapped is None:
        return None
    nr, nc = mapped
    return f"{get_column_letter(nc)}{nr}"


def expected_pane_splits(
    coord_map: dict[str, Any],
    sheet: str,
    old_x_split: int,
    old_y_split: int,
) -> tuple[int, int]:
    """Compute expected ``(x_split, y_split)`` after insertions/deletions above/left of freeze lines."""
    ops = coord_map.get("ops", [])
    xs, ys = int(old_x_split), int(old_y_split)
    for op in ops:
        if op.get("sheet") != sheet:
            continue
        kind = op.get("op")
        count = int(op.get("count", 1))
        if kind == "insert_columns" and xs > 0:
            at_col = (
                column_index_from_string(str(op["at"]))
                if isinstance(op["at"], str) and not str(op["at"]).isdigit()
                else int(op["at"])
            )
            if at_col <= xs:
                xs += count
        elif kind == "delete_columns" and xs > 0:
            at_col = (
                column_index_from_string(str(op["at"]))
                if isinstance(op["at"], str) and not str(op["at"]).isdigit()
                else int(op["at"])
            )
            if at_col <= xs:
                xs = max(0, xs - min(count, xs - at_col + 1))
        elif kind == "insert_rows" and ys > 0:
            at_row = int(op["at"])
            if at_row <= ys:
                ys += count
        elif kind == "delete_rows" and ys > 0:
            at_row = int(op["at"])
            if at_row <= ys:
                ys = max(0, ys - min(count, ys - at_row + 1))
    return xs, ys


def _normalize_modified_sheet_views(
    xlsx_path: Path,
    modified_sheets: set[str],
    base_fp: dict[str, Any],
    coord_map: dict[str, Any],
) -> None:
    """Keep only expected freeze splits on modified sheets and scroll view near recent quarter.

    Untouched sheets are never modified. Uses surgical XML patching so formulas,
    cached values, drawings, and styles remain verbatim.
    """
    if not modified_sheets:
        return
    infos, payload = model_xlsx_hooks._read_package(xlsx_path)
    sheet_parts = model_xlsx_hooks._sheet_parts(payload)
    changed = False

    wb = openpyxl.load_workbook(xlsx_path, data_only=False)
    try:
        for sh_name in sorted(modified_sheets):
            part = sheet_parts.get(sh_name)
            if not part or part not in payload or sh_name not in wb.sheetnames:
                continue
            ws = wb[sh_name]
            b_sh = (base_fp.get("sheets") or {}).get(sh_name)
            if b_sh is not None:
                b_pane = b_sh.get("freeze_panes") or {}
                exp_x, exp_y = expected_pane_splits(
                    coord_map,
                    sh_name,
                    int(b_pane.get("x_split") or 0),
                    int(b_pane.get("y_split") or 0),
                )
            else:
                exp_x, exp_y = model_style.read_freeze_splits(ws)
            if exp_x <= 0 and exp_y <= 0:
                continue
            tl_cell, act_cell = model_style.compute_view_scroll_cells(ws, exp_x, exp_y)
            sh_root = etree.fromstring(payload[part], _XML)
            if model_style.patch_sheet_view_xml(sh_root, exp_x, exp_y, tl_cell, act_cell):
                payload[part] = etree.tostring(
                    sh_root, xml_declaration=True, encoding="UTF-8", standalone=True
                )
                changed = True
    finally:
        wb.close()

    if changed:
        tmp = xlsx_path.with_name(xlsx_path.name + ".view.tmp")
        with zipfile.ZipFile(tmp, "w") as zout:
            for info in infos:
                zout.writestr(info, payload[info.filename], compress_type=info.compress_type)
        os.replace(tmp, xlsx_path)


def _extend_cf_sqref_for_appended_cols(xlsx_path: Path, sheet_name: str, added_cols: list[str]) -> None:
    """Extend standard ``<conditionalFormatting sqref>`` ranges when columns are appended at right (§8.8 #3)."""
    if not added_cols:
        return
    added_indices = sorted(column_index_from_string(c) for c in added_cols)
    min_added, max_added = added_indices[0], added_indices[-1]
    infos, payload = model_xlsx_hooks._read_package(xlsx_path)
    part = model_xlsx_hooks._sheet_parts(payload).get(sheet_name)
    if not part or part not in payload:
        return
    root = etree.fromstring(payload[part], _XML)
    changed = False
    rng_re = re.compile(r"^([A-Za-z]{1,3})(\d+):([A-Za-z]{1,3})(\d+)$")
    for cf_el in root.findall(f"{{{_SML}}}conditionalFormatting"):
        sqref = (cf_el.get("sqref") or "").strip()
        if not sqref:
            continue
        new_tokens = []
        for tok in sqref.split():
            m = rng_re.match(tok)
            if m:
                c1, r1, c2, r2 = m.groups()
                c2_i = column_index_from_string(c2)
                if c2_i == min_added - 1:
                    new_tokens.append(f"{c1}{r1}:{get_column_letter(max_added)}{r2}")
                    changed = True
                    continue
            new_tokens.append(tok)
        if changed:
            cf_el.set("sqref", " ".join(new_tokens))
    if changed:
        payload[part] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
        tmp = xlsx_path.with_name(xlsx_path.name + ".cf.tmp")
        with zipfile.ZipFile(tmp, "w") as zout:
            for info in infos:
                zout.writestr(info, payload[info.filename], compress_type=info.compress_type)
        os.replace(tmp, xlsx_path)


def _preserve_calcpr_from_donor(target_path: Path, donor_path: Path) -> None:
    """Ensure openpyxl's save did not alter ``<calcPr>`` relative to ``donor_path``."""
    with zipfile.ZipFile(donor_path, "r") as zf:
        donor_wb = etree.fromstring(zf.read("xl/workbook.xml"), _XML)
    donor_calc = donor_wb.find(f"{{{_SML}}}calcPr")
    infos, payload = model_xlsx_hooks._read_package(target_path)
    tgt_wb = etree.fromstring(payload["xl/workbook.xml"], _XML)
    tgt_calc = tgt_wb.find(f"{{{_SML}}}calcPr")
    if donor_calc is None:
        if tgt_calc is not None:
            tgt_wb.remove(tgt_calc)
    else:
        if tgt_calc is not None:
            tgt_wb.replace(tgt_calc, copy.deepcopy(donor_calc))
        else:
            model_xlsx_hooks._insert_wb_element_in_schema_order(tgt_wb, copy.deepcopy(donor_calc))
    payload["xl/workbook.xml"] = etree.tostring(tgt_wb, encoding="UTF-8", xml_declaration=True)
    tmp = target_path.with_name(target_path.name + ".cpr.tmp")
    with zipfile.ZipFile(tmp, "w") as zout:
        for info in infos:
            zout.writestr(info, payload[info.filename], compress_type=info.compress_type)
    os.replace(tmp, target_path)


def _clone_cell_style(src_cell: Any, dst_cell: Any) -> None:
    if src_cell.has_style:
        dst_cell.font = copy.copy(src_cell.font)
        dst_cell.fill = copy.copy(src_cell.fill)
        dst_cell.border = copy.copy(src_cell.border)
        dst_cell.alignment = copy.copy(src_cell.alignment)
        dst_cell.number_format = src_cell.number_format
        dst_cell.protection = copy.copy(src_cell.protection)


def _build_post_edit_dep_graph(
    workbook_path: Path,
) -> tuple[
    dict[tuple[str, str], set[tuple[str, str]]],
    dict[tuple[str, str], list[tuple[str, int, int, int, int]]],
]:
    """Build lightweight post-edit formula dependency graph (with defined_names + tables expanded)."""
    wb = openpyxl.load_workbook(workbook_path, data_only=False)
    try:
        tables = model_fingerprint._extract_tables_index(wb)
        defined_names: list[dict[str, str]] = []
        for name, dn in wb.defined_names.items():
            defined_names.append({"name": name, "scope": "workbook", "expression": str(dn.attr_text or "")})
        for ws in wb.worksheets:
            for name, dn in getattr(ws, "defined_names", {}).items():
                defined_names.append({"name": name, "scope": ws.title, "expression": str(dn.attr_text or "")})

        cell_deps: dict[tuple[str, str], set[tuple[str, str]]] = {}
        rect_deps: dict[tuple[str, str], list[tuple[str, int, int, int, int]]] = {}
        for ws in wb.worksheets:
            sname = ws.title
            for r, c, cell in model_style._iter_stored_cells(ws):
                f_txt = model_fingerprint._extract_formula_text(cell.value)
                if f_txt is None:
                    continue
                coord = f"{get_column_letter(c)}{r}"
                refs, rects, _, _ = model_fingerprint.expand_defined_names_in_expr(
                    f_txt, sname, defined_names, tables=tables
                )
                node = (sname, coord)
                cell_deps[node] = refs
                if rects:
                    rect_deps[node] = rects
        return cell_deps, rect_deps
    finally:
        wb.close()


def _node_in_rects(
    node: tuple[str, str],
    rects: list[tuple[str, int, int, int, int]],
) -> bool:
    sh, coord = node
    col_s, row_i = coordinate_from_string(coord)
    col_i = column_index_from_string(col_s)
    for rsh, r1, c1, r2, c2 in rects:
        if rsh == sh and r1 <= row_i <= r2 and c1 <= col_i <= c2:
            return True
    return False


def _find_downstream_formulas(
    seed_nodes: set[tuple[str, str]],
    cell_deps: dict[tuple[str, str], set[tuple[str, str]]],
    rect_deps: dict[tuple[str, str], list[tuple[str, int, int, int, int]]],
) -> set[tuple[str, str]]:
    """Return all formula nodes that transitively depend on any node in ``seed_nodes``."""
    if not seed_nodes:
        return set()
    # Reverse adjacency for direct cell edges
    rev: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
    for src, targets in cell_deps.items():
        for tgt in targets:
            rev[tgt].add(src)

    # Pre-index rect dependencies by referenced sheet
    rect_by_sheet: dict[str, list[tuple[tuple[str, str], int, int, int, int]]] = defaultdict(list)
    for src, rects in rect_deps.items():
        for rsh, r1, c1, r2, c2 in rects:
            rect_by_sheet[rsh].append((src, r1, c1, r2, c2))

    reached: set[tuple[str, str]] = set()
    queue = list(seed_nodes)
    visited = set(seed_nodes)
    while queue:
        cur = queue.pop(0)
        # Direct cell dependents
        for dep in rev.get(cur, ()):
            if dep not in reached:
                reached.add(dep)
            if dep not in visited:
                visited.add(dep)
                queue.append(dep)
        # Range-rect dependents
        sh, coord = cur
        if sh in rect_by_sheet:
            col_s, row_i = coordinate_from_string(coord)
            col_i = column_index_from_string(col_s)
            for dep, r1, c1, r2, c2 in rect_by_sheet[sh]:
                if r1 <= row_i <= r2 and c1 <= col_i <= c2:
                    if dep not in reached:
                        reached.add(dep)
                    if dep not in visited:
                        visited.add(dep)
                        queue.append(dep)
    return reached


def _is_empty_cache_workbook(baseline_path: Path) -> bool:
    """Inspect baseline OOXML directly (independent of any external fingerprint) to detect empty-cache templates."""
    raw_states = model_xlsx_hooks.extract_raw_xml_cell_states(baseline_path)
    formula_count = 0
    cached_formula_count = 0
    for cells in raw_states.values():
        for meta in cells.values():
            if not meta.get("has_formula"):
                continue
            formula_count += 1
            if meta.get("has_v") and (not meta.get("v_is_empty") or meta.get("t") is not None):
                cached_formula_count += 1
    if formula_count > 0 and cached_formula_count == 0:
        return True
    if baseline_path.name == "default_model_template.xlsx" and cached_formula_count == 0:
        return True
    return False


def _is_empty_cache_template(
    fp: dict[str, Any],
    baseline_path: Path | None = None,
) -> bool:
    """Return True when the baseline workbook is an empty-cache template (e.g. default_model_template.xlsx).

    When ``baseline_path`` exists on disk, inspects the workbook OOXML directly so an external/stale
    fingerprint can never mask an empty-cache template.
    """
    if baseline_path is not None and baseline_path.is_file():
        return _is_empty_cache_workbook(baseline_path)
    formula_count = 0
    cached_formula_count = 0
    for sh_data in (fp.get("sheets") or {}).values():
        for cmeta in (sh_data.get("cells") or {}).values():
            if cmeta.get("category") != "formula":
                continue
            formula_count += 1
            if cmeta.get("cached_value") is not None or cmeta.get("cached_t") is not None:
                cached_formula_count += 1
    if formula_count > 0 and cached_formula_count == 0:
        return True
    if baseline_path is not None and baseline_path.name == "default_model_template.xlsx" and cached_formula_count == 0:
        return True
    return False


def _build_keep_cache_spec(
    fingerprint: dict[str, Any],
    coord_map: dict[str, Any],
    donor_path: Path,
    ticker: str,
    touched_formula_cells: dict[str, list[str]],
    *,
    touched_cells: dict[str, list[str]] | None = None,
    editing_path: Path | None = None,
    engine: str = "libreoffice",
    backfill_empty_formulas: bool = False,
) -> dict[str, Any]:
    tk = ticker.strip().upper()
    skip_sheets: list[str] = []
    for sh_entry in fingerprint.get("sheet_order") or []:
        tag = sh_entry.get("company_tag")
        if tag is not None and str(tag).upper() != tk:
            skip_sheets.append(sh_entry["name"])
    skip_sheets_set = set(skip_sheets)

    touched_all_map: dict[str, set[str]] = {
        sh: {str(c).upper() for c in coords}
        for sh, coords in (touched_cells or {}).items()
    }
    touched_f_map: dict[str, set[str]] = {
        sh: {str(c).upper() for c in coords}
        for sh, coords in (touched_formula_cells or {}).items()
    }

    skip_cells_map: dict[str, set[str]] = defaultdict(set)
    # 1. External link baseline cells (includes cells referencing external defined_names)
    for item in (fingerprint.get("external_links_baseline") or {}).get("cells") or []:
        sh = item.get("sheet")
        cell = item.get("cell")
        if sh and cell:
            mapped = map_coord_str(coord_map, sh, cell)
            if mapped:
                skip_cells_map[sh].add(mapped.upper())

    # 2. Plugin & external_link cells
    for sh_name, sh_data in (fingerprint.get("sheets") or {}).items():
        for coord, cmeta in (sh_data.get("cells") or {}).items():
            if cmeta.get("category") == "formula" and cmeta.get("subcategory") in ("plugin", "external_link"):
                mapped = map_coord_str(coord_map, sh_name, coord)
                if mapped:
                    skip_cells_map[sh_name].add(mapped.upper())

    # 3. Circular baseline SCC cells (mapped through coord_map; includes defined_names cycles)
    for scc in fingerprint.get("circular_baseline") or []:
        for node in scc:
            if "!" in node:
                sh_name, coord = node.rsplit("!", 1)
                mapped = map_coord_str(coord_map, sh_name, coord)
                if mapped:
                    skip_cells_map[sh_name].add(mapped.upper())

    # Remove any exempt coordinate that the user explicitly overwrote in this edit
    for sh_name in list(skip_cells_map):
        if sh_name in touched_all_map:
            skip_cells_map[sh_name] -= touched_all_map[sh_name]
        if not skip_cells_map[sh_name]:
            del skip_cells_map[sh_name]

    # Compute exempt_downstream_cells & recalc_target_cells from post-edit dependency graph
    exempt_downstream_map: dict[str, set[str]] = defaultdict(set)
    recalc_targets_map: dict[str, set[str]] = defaultdict(set)
    if editing_path is not None and editing_path.is_file():
        cell_deps, rect_deps = _build_post_edit_dep_graph(editing_path)
        exempt_seeds: set[tuple[str, str]] = {
            (sh, crd)
            for sh, crds in skip_cells_map.items()
            if sh not in skip_sheets_set
            for crd in crds
        }
        down_exempt = _find_downstream_formulas(exempt_seeds, cell_deps, rect_deps)
        for sh, crd in down_exempt:
            if sh not in skip_sheets_set and crd not in skip_cells_map.get(sh, set()) and crd not in touched_f_map.get(sh, set()):
                exempt_downstream_map[sh].add(crd)

        touched_seeds: set[tuple[str, str]] = {
            (sh, crd)
            for sh, crds in touched_all_map.items()
            if sh not in skip_sheets_set
            for crd in crds
        }
        for sh, crds in touched_f_map.items():
            if sh not in skip_sheets_set:
                for crd in crds:
                    recalc_targets_map[sh].add(crd)
                    touched_seeds.add((sh, crd))
        down_touched = _find_downstream_formulas(touched_seeds, cell_deps, rect_deps)
        for sh, crd in down_touched:
            if (
                sh not in skip_sheets_set
                and crd not in skip_cells_map.get(sh, set())
                and crd not in exempt_downstream_map.get(sh, set())
            ):
                recalc_targets_map[sh].add(crd)

    return {
        "cache_donor_path": str(donor_path),
        "engine": engine,
        "allow_external_links": True,
        "skip_sheets": sorted(set(skip_sheets)),
        "skip_cells": {sh: sorted(coords) for sh, coords in sorted(skip_cells_map.items()) if coords},
        "exempt_downstream_cells": {
            sh: sorted(coords) for sh, coords in sorted(exempt_downstream_map.items()) if coords
        },
        "touched_cells": {
            sh: sorted(coords) for sh, coords in sorted(touched_all_map.items()) if coords
        },
        "touched_formula_cells": {
            sh: sorted(set(c.upper() for c in coords))
            for sh, coords in sorted(touched_formula_cells.items())
            if coords
        },
        "recalc_target_cells": {
            sh: sorted(coords) for sh, coords in sorted(recalc_targets_map.items()) if coords
        },
        "backfill_empty_formulas": bool(backfill_empty_formulas),
        "from_default_template": bool(backfill_empty_formulas),
        "skip_error_writeback": True,
    }


def _norm_opt_run_id(val: Any) -> str | None:
    if isinstance(val, str) and val.strip():
        return val.strip()
    return None


def _normalize_temp_file_records(
    raw_records: Any,
    raw_paths: Any,
    default_run_id: str | None,
) -> list[dict[str, Any]]:
    """Return deduplicated ``[{"path": ..., "run_id": ...}]`` preserving each file's creating ``run_id``."""
    out: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    def_rid = _norm_opt_run_id(default_run_id)

    def _add(path_val: Any, rid_val: Any) -> None:
        if not isinstance(path_val, str) or not path_val.strip():
            return
        p_str = path_val.strip()
        rid = _norm_opt_run_id(rid_val)
        if p_str in seen:
            idx = seen[p_str]
            # Never overwrite an already-recorded creating run_id with a newer run's id
            if out[idx]["run_id"] is None and rid is not None:
                out[idx]["run_id"] = rid
            return
        seen[p_str] = len(out)
        out.append({"path": p_str, "run_id": rid})

    if isinstance(raw_records, list):
        for item in raw_records:
            if isinstance(item, dict):
                _add(item.get("path"), item.get("run_id") if "run_id" in item else def_rid)
            elif isinstance(item, str):
                _add(item, def_rid)
    if isinstance(raw_paths, list):
        for item in raw_paths:
            if isinstance(item, dict):
                _add(item.get("path"), item.get("run_id") if "run_id" in item else def_rid)
            elif isinstance(item, str):
                _add(item, def_rid)
    return out


_DISCLOSURE_SOURCE_NOTE_RE = re.compile(
    r"(?:\b(?:10-[KQ]|20-F|40-F|6-K|8-K|EX-?99(?:\.\d+)?|SEC|EDGAR|XBRL)\b"
    r"|https?://|\.(?:pdf|html?|pptx?|md|txt|json|csv)\b"
    r"|data/(?:filings|sec)/|work/uploads/"
    r"|\b(?:actuals?|filed|filing|press\s+release|earnings\s+release|earnings\s+announcement|presentation|transcript|disclosed|reported|recast|restated)\b"
    r"|业绩|公告|财报|新闻稿|年报|季报|中报|披露|重述|来源|出处)",
    re.IGNORECASE,
)


def _merge_source_notes(
    prior_notes: dict[str, Any],
    delta_notes: dict[str, Any],
    delta_cm: dict[str, Any],
    delta_ops: list[dict[str, Any]],
) -> dict[str, str]:
    """Merge ``coord_map['source_notes']`` across incremental fix rounds."""
    out: dict[str, str] = {}
    for raw_k, raw_v in (prior_notes or {}).items():
        if not isinstance(raw_k, str) or not isinstance(raw_v, str) or not raw_v.strip():
            continue
        k = raw_k.strip()
        v = raw_v.strip()
        if "!" in k and delta_ops:
            sh, ref = k.split("!", 1)
            if ref == "*":
                out[k] = v
            elif re.fullmatch(r"[A-Za-z]+", ref):
                ci = column_index_from_string(ref.upper())
                mapped = map_coord(delta_cm, sh, 1, ci)
                if mapped is not None:
                    out[f"{sh}!{get_column_letter(mapped[1])}"] = v
            else:
                nc = map_coord_str(delta_cm, sh, ref)
                if nc:
                    out[f"{sh}!{nc.upper()}"] = v
        else:
            out[k] = v
    for raw_k, raw_v in (delta_notes or {}).items():
        if not isinstance(raw_k, str) or not isinstance(raw_v, str) or not raw_v.strip():
            continue
        k = raw_k.strip()
        v = raw_v.strip()
        if "!" not in k or k.endswith("!*"):
            prev = out.get(k)
            if prev and prev != v:
                parts = [p.strip() for p in prev.split(" ; ") if p.strip()]
                if v not in parts:
                    parts.append(v)
                out[k] = " ; ".join(parts)
            else:
                out[k] = v
        else:
            out[k] = v
    return dict(sorted(out.items()))


def _merge_coord_maps(
    prior_cm: dict[str, Any],
    delta_cm: dict[str, Any],
    *,
    invalidated_recast: dict[str, set[str]] | None = None,
) -> dict[str, Any]:
    """Merge an incremental fix round's ``delta_cm`` onto a prior ``coord_map``."""
    delta_ops = list(delta_cm.get("ops") or [])

    def _map_cell_sets(prior_map: dict[str, list[str]], delta_map: dict[str, list[str]]) -> dict[str, set[str]]:
        out: dict[str, set[str]] = defaultdict(set)
        for sh, coords in (prior_map or {}).items():
            for c in coords or ():
                nc = map_coord_str(delta_cm, sh, str(c)) if delta_ops else str(c).upper()
                if nc:
                    out[sh].add(nc.upper())
        for sh, coords in (delta_map or {}).items():
            for c in coords or ():
                out[sh].add(str(c).upper())
        return out

    def _map_col_sets(prior_map: dict[str, list[str]], delta_map: dict[str, list[str]]) -> dict[str, list[str]]:
        out: dict[str, set[str]] = defaultdict(set)
        for sh, cols in (prior_map or {}).items():
            for col_l in cols or ():
                if delta_ops:
                    ci = column_index_from_string(str(col_l).upper())
                    mapped = map_coord(delta_cm, sh, 1, ci)
                    if mapped is not None:
                        out[sh].add(get_column_letter(mapped[1]))
                else:
                    out[sh].add(str(col_l).upper())
        for sh, cols in (delta_map or {}).items():
            for col_l in cols or ():
                out[sh].add(str(col_l).upper())
        return {sh: sorted(cs, key=column_index_from_string) for sh, cs in sorted(out.items()) if cs}

    def _map_row_sets(prior_map: dict[str, list[int]], delta_map: dict[str, list[int]]) -> dict[str, list[int]]:
        out: dict[str, set[int]] = defaultdict(set)
        for sh, rows in (prior_map or {}).items():
            for r in rows or ():
                if delta_ops:
                    mapped = map_coord(delta_cm, sh, int(r), 1)
                    if mapped is not None:
                        out[sh].add(mapped[0])
                else:
                    out[sh].add(int(r))
        for sh, rows in (delta_map or {}).items():
            for r in rows or ():
                out[sh].add(int(r))
        return {sh: sorted(rs) for sh, rs in sorted(out.items()) if rs}

    touched = _map_cell_sets(prior_cm.get("touched_cells") or {}, delta_cm.get("touched_cells") or {})
    touched_f = _map_cell_sets(prior_cm.get("touched_formula_cells") or {}, delta_cm.get("touched_formula_cells") or {})
    rollover = _map_cell_sets(prior_cm.get("rollover_actual_cells") or {}, delta_cm.get("rollover_actual_cells") or {})
    recast = _map_cell_sets(prior_cm.get("recast_actual_cells") or {}, delta_cm.get("recast_actual_cells") or {})
    consensus = _map_cell_sets(
        prior_cm.get("consensus_snapshot_cells") or {},
        delta_cm.get("consensus_snapshot_cells") or {},
    )

    # Cells overwritten in this incremental round update their formula vs rollover/recast classification
    for sh, d_cells in (delta_cm.get("touched_cells") or {}).items():
        d_formulas = {str(c).upper() for c in (delta_cm.get("touched_formula_cells") or {}).get(sh, ())}
        d_rollover = {str(c).upper() for c in (delta_cm.get("rollover_actual_cells") or {}).get(sh, ())}
        d_recast = {str(c).upper() for c in (delta_cm.get("recast_actual_cells") or {}).get(sh, ())}
        for raw_c in d_cells or ():
            cu = str(raw_c).upper()
            if cu in d_formulas:
                rollover[sh].discard(cu)
                recast[sh].discard(cu)
            else:
                touched_f[sh].discard(cu)
                if cu not in d_rollover:
                    rollover[sh].discard(cu)
                if cu not in d_recast:
                    recast[sh].discard(cu)

    for sh, bad_cs in (invalidated_recast or {}).items():
        for raw_c in bad_cs or ():
            recast[sh].discard(str(raw_c).upper())

    prior_donor = prior_cm.get("cache_donor_path")
    keep_prior_donor = bool(not delta_ops and prior_donor and Path(str(prior_donor)).is_file())
    prior_run_id = _norm_opt_run_id(prior_cm.get("run_id"))
    delta_run_id = _norm_opt_run_id(delta_cm.get("run_id"))
    prior_donor_run_id = (
        _norm_opt_run_id(prior_cm.get("cache_donor_run_id"))
        if "cache_donor_run_id" in prior_cm
        else prior_run_id
    )

    merged = dict(delta_cm)
    merged["baseline_path"] = prior_cm.get("baseline_path") or delta_cm.get("baseline_path")
    merged["baseline_sha256"] = prior_cm.get("baseline_sha256") or delta_cm.get("baseline_sha256")
    merged["cache_donor_path"] = str(prior_donor) if keep_prior_donor else delta_cm.get("cache_donor_path")
    merged["cache_donor_run_id"] = (
        prior_donor_run_id
        if keep_prior_donor
        else (
            _norm_opt_run_id(delta_cm.get("cache_donor_run_id"))
            if "cache_donor_run_id" in delta_cm
            else delta_run_id
        )
    )
    merged["ops"] = list(prior_cm.get("ops") or []) + delta_ops
    merged["touched_cells"] = {sh: sorted(cs) for sh, cs in sorted(touched.items()) if cs}
    merged["touched_formula_cells"] = {sh: sorted(cs) for sh, cs in sorted(touched_f.items()) if cs}
    merged["rollover_actual_cells"] = {sh: sorted(cs) for sh, cs in sorted(rollover.items()) if cs}
    merged["recast_actual_cells"] = {sh: sorted(cs) for sh, cs in sorted(recast.items()) if cs}
    merged["consensus_snapshot_cells"] = {sh: sorted(cs) for sh, cs in sorted(consensus.items()) if cs}
    merged["added_period_cols"] = _map_col_sets(
        prior_cm.get("added_period_cols") or {}, delta_cm.get("added_period_cols") or {}
    )
    merged["rollover_actual_cols"] = _map_col_sets(
        prior_cm.get("rollover_actual_cols") or {}, delta_cm.get("rollover_actual_cols") or {}
    )
    merged["added_rows"] = _map_row_sets(
        prior_cm.get("added_rows") or {}, delta_cm.get("added_rows") or {}
    )
    merged_source_notes = _merge_source_notes(
        prior_cm.get("source_notes") if isinstance(prior_cm.get("source_notes"), dict) else {},
        delta_cm.get("source_notes") if isinstance(delta_cm.get("source_notes"), dict) else {},
        delta_cm,
        delta_ops,
    )
    if merged_source_notes:
        merged["source_notes"] = merged_source_notes
    merged["from_default_template"] = bool(prior_cm.get("from_default_template")) or bool(
        delta_cm.get("from_default_template")
    )
    merged_gc_warnings = list(
        dict.fromkeys(
            [
                *(prior_cm.get("gridcraft_warnings") or []),
                *(delta_cm.get("gridcraft_warnings") or []),
            ]
        )
    )
    if merged_gc_warnings:
        merged["gridcraft_warnings"] = merged_gc_warnings
    prior_temp_records = _normalize_temp_file_records(
        prior_cm.get("round_temp_file_records"),
        prior_cm.get("round_temp_files"),
        prior_run_id,
    )
    delta_temp_records = _normalize_temp_file_records(
        delta_cm.get("round_temp_file_records"),
        delta_cm.get("round_temp_files"),
        delta_run_id,
    )
    merged_temp_records = _normalize_temp_file_records(
        [*prior_temp_records, *delta_temp_records],
        None,
        None,
    )
    merged["round_temp_file_records"] = merged_temp_records
    # Expose only temp files created by THIS run in round_temp_files so publish_receipt["temp_files"]
    # never inherits another run's temp files across resume/rework merges.
    merged["round_temp_files"] = [
        rec["path"] for rec in merged_temp_records if rec.get("run_id") == delta_run_id
    ]
    if prior_cm.get("mode"):
        merged["mode"] = prior_cm["mode"]
    if prior_cm.get("actuals_prefill_applied") or delta_cm.get("actuals_prefill_applied"):
        merged["actuals_prefill_applied"] = True
    merged.pop("staging", None)
    return merged


def _resolve_run_id(run_id: str | None, progress_path: str | Path | None, ws_root: Path) -> str | None:
    if isinstance(run_id, str) and run_id.strip():
        return run_id.strip()
    if progress_path is None or not str(progress_path).strip():
        return None
    p = Path(progress_path).expanduser()
    cand = p if p.is_absolute() else (ws_root / p)
    if not cand.is_file() and not p.is_absolute() and p.is_file():
        cand = p
    if not cand.is_file():
        return None
    try:
        doc = json.loads(cand.read_text(encoding="utf-8"))
    except Exception:
        return None
    if isinstance(doc, dict) and isinstance(doc.get("run_id"), str) and doc["run_id"].strip():
        return doc["run_id"].strip()
    return None


def apply_edit_plan(
    *,
    baseline_path: str | Path,
    ticker: str,
    plan: dict[str, Any],
    output_path: str | Path | None = None,
    workspace_dir: str | Path | None = None,
    fingerprint: dict[str, Any] | None = None,
    coord_map_out: str | Path | None = None,
    donor_out: str | Path | None = None,
    spec_out: str | Path | None = None,
    expected_baseline_sha256: str | None = None,
    skip_recalc: bool = False,
    recalc_timeout: int = 120,
    recalc_mod_override: Any | None = None,
    mode: str = "auto",
    in_place: bool = False,
    staging: bool = False,
    prior_coord_map: dict[str, Any] | None = None,
    run_id: str | None = None,
    progress_path: str | Path | None = None,
) -> dict[str, Any]:
    """Execute P0 controlled edit plan and return structured result with ``coord_map``."""
    cleanup_state: dict[str, Any] = {"auto_donor": None, "editing_tmp": None, "published_receipt": False}
    try:
        return _apply_edit_plan_core(
            baseline_path=baseline_path,
            ticker=ticker,
            plan=plan,
            output_path=output_path,
            workspace_dir=workspace_dir,
            fingerprint=fingerprint,
            coord_map_out=coord_map_out,
            donor_out=donor_out,
            spec_out=spec_out,
            expected_baseline_sha256=expected_baseline_sha256,
            skip_recalc=skip_recalc,
            recalc_timeout=recalc_timeout,
            recalc_mod_override=recalc_mod_override,
            mode=mode,
            in_place=in_place,
            staging=staging,
            prior_coord_map=prior_coord_map,
            run_id=run_id,
            progress_path=progress_path,
            _cleanup_state=cleanup_state,
        )
    except BaseException:
        ed_tmp = cleanup_state.get("editing_tmp")
        if isinstance(ed_tmp, Path):
            ed_tmp.unlink(missing_ok=True)
        auto_donor = cleanup_state.get("auto_donor")
        if isinstance(auto_donor, Path) and not cleanup_state.get("published_receipt"):
            auto_donor.unlink(missing_ok=True)
        raise


def _apply_edit_plan_core(
    *,
    baseline_path: str | Path,
    ticker: str,
    plan: dict[str, Any],
    output_path: str | Path | None = None,
    workspace_dir: str | Path | None = None,
    fingerprint: dict[str, Any] | None = None,
    coord_map_out: str | Path | None = None,
    donor_out: str | Path | None = None,
    spec_out: str | Path | None = None,
    expected_baseline_sha256: str | None = None,
    skip_recalc: bool = False,
    recalc_timeout: int = 120,
    recalc_mod_override: Any | None = None,
    mode: str = "auto",
    in_place: bool = False,
    staging: bool = False,
    prior_coord_map: dict[str, Any] | None = None,
    run_id: str | None = None,
    progress_path: str | Path | None = None,
    _cleanup_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Core implementation of ``apply_edit_plan``."""
    if staging and in_place:
        raise ValueError("Refusing --staging combined with --in-place")
    base_raw = Path(baseline_path).expanduser()
    if in_place and base_raw.is_symlink():
        raise ValueError(f"Refusing --in-place edit on symlink baseline workbook: {base_raw}")
    base = base_raw.resolve()
    if not base.is_file():
        raise FileNotFoundError(f"baseline workbook not found: {base}")

    if in_place and not (isinstance(expected_baseline_sha256, str) and expected_baseline_sha256.strip()):
        raise ValueError(
            "Refusing --in-place edit without --expected-baseline-sha256: in-place edits must verify target workbook hash"
        )

    base_sha = model_fingerprint.file_sha256(base)
    if expected_baseline_sha256:
        want = expected_baseline_sha256.strip().lower()
        if base_sha != want:
            raise ValueError(
                f"baseline sha256 mismatch: expected {want}, got {base_sha} ({base})"
            )

    if fingerprint is not None:
        fp_sha = str(fingerprint.get("source_sha256") or "").strip().lower()
        if not fp_sha or fp_sha != base_sha:
            raise ValueError(
                f"fingerprint source_sha256 mismatch: expected {base_sha}, got {fp_sha or '<missing>'} ({base})"
            )
        fp = fingerprint
    else:
        fp = model_fingerprint.build_fingerprint(base, ticker=ticker)

    is_explicit_new_build = (
        str(mode).strip().lower() == "build"
        or str(plan.get("mode") or "").strip().lower() == "build"
        or base.name == "default_model_template.xlsx"
    )
    is_template_build = is_explicit_new_build or _is_empty_cache_workbook(base)
    if is_template_build and skip_recalc and not staging:
        raise ValueError(
            "Refusing --skip-recalc on default-template / build mode: recalculation is required so formulas do not ship with empty cached values"
        )

    cand, ws_root, model_root = _resolve_and_validate_output_path(
        output_path=output_path,
        workspace_dir=workspace_dir,
        base=base,
        ticker=ticker,
        naming_mode=fp.get("naming_mode", "auto"),
        in_place=in_place,
        staging=staging,
    )
    if in_place and cand != base:
        raise ValueError(
            f"Refusing --in-place edit where output path differs from baseline: out={cand} vs baseline={base}"
        )
    if cand == base and not in_place:
        raise ValueError("Refusing to overwrite read-only baseline workbook in place")
    if prior_coord_map is not None:
        orig_base_raw = prior_coord_map.get("baseline_path")
        if orig_base_raw and Path(str(orig_base_raw)).expanduser().resolve() == cand:
            raise ValueError("Refusing to overwrite original read-only baseline workbook in place")
    if not in_place and not staging and (cand.exists() or cand.is_symlink()):
        raise ValueError(f"Refusing to overwrite existing model version: {cand}")
    cand.parent.mkdir(parents=True, exist_ok=True)
    # Re-verify real path after directory creation in case an intermediate component was a symlink.
    if staging:
        if (ws_root / "research").is_symlink():
            raise ValueError(f"Refusing symlink workspace research/ directory: {ws_root / 'research'}")
        real_cand = cand.parent.resolve() / cand.name
        res_root = (ws_root / "research").resolve()
        if (
            not real_cand.is_relative_to(res_root)
            or not real_cand.is_relative_to(ws_root)
            or "model_dump" not in real_cand.relative_to(res_root).parts[:-1]
        ):
            raise ValueError(
                f"Refusing --staging output path outside <workspace>/research/.../model_dump/: {real_cand}"
            )
    else:
        if (ws_root / "model").is_symlink():
            raise ValueError(f"Refusing symlink workspace model/ directory: {ws_root / 'model'}")
        real_cand = cand.parent.resolve() / cand.name
        if real_cand == model_root or not real_cand.is_relative_to(model_root) or not real_cand.is_relative_to(ws_root):
            raise ValueError(
                f"Refusing output path outside workspace model/: {real_cand} (expected under {model_root})"
            )

    norm_run_id = _resolve_run_id(run_id, progress_path, ws_root)
    run_tok = _safe_run_token(norm_run_id)
    edit_uid = f"{run_tok}.{os.getpid()}.{uuid.uuid4().hex[:8]}" if run_tok else f"{os.getpid()}.{uuid.uuid4().hex[:8]}"

    tk = ticker.strip().upper()
    non_target_sheets: set[str] = {
        str(entry["name"])
        for entry in (fp.get("sheet_order") or [])
        if entry.get("company_tag") is not None and str(entry["company_tag"]).upper() != tk
    }
    known_sheets: set[str] = set((fp.get("sheets") or {}).keys())

    # Validate target scope & consensus-snapshot zone BEFORE mutating donor or workbook (Codex R2 #3)
    ops = list(plan.get("ops") or [])
    for op in ops:
        op_sh = str(op.get("sheet") or "")
        if op_sh in non_target_sheets:
            raise ValueError(
                f"Refusing structural op {op.get('op')!r} on non-target company sheet {op_sh!r} for ticker {tk}"
            )
        if known_sheets and op_sh not in known_sheets:
            raise ValueError(f"Unknown sheet in structural ops: {op_sh!r}")
    for clone_spec in plan.get("clone_columns") or []:
        c_sh = str(clone_spec.get("sheet") or "")
        if c_sh in non_target_sheets:
            raise ValueError(
                f"Refusing column clone on non-target company sheet {c_sh!r} for ticker {tk}"
            )
    for edit in plan.get("cell_edits") or []:
        e_sh = str(edit.get("sheet") or "")
        if e_sh in non_target_sheets:
            raise ValueError(
                f"Refusing cell edit on non-target company sheet {e_sh!r} for ticker {tk}"
            )
        if edit.get("is_consensus_snapshot"):
            low_sh = e_sh.lower()
            if not any(k in low_sh for k in ("vs consensus", "street vs house", "consensus")):
                raise ValueError(
                    f"Refusing consensus snapshot write (is_consensus_snapshot=True) on non-consensus sheet {e_sh!r}"
                )

    donor_path = (
        Path(donor_out).expanduser().resolve()
        if donor_out
        else cand.parent / (
            f".{tk}-pre-openpyxl-{cand.stem}.{edit_uid}-inc.xlsx"
            if (in_place or prior_coord_map is not None)
            else f".{tk}-pre-openpyxl-{cand.stem}.{edit_uid}.xlsx"
        )
    )
    donor_path.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(base, donor_path)
    if _cleanup_state is not None and not donor_out:
        _cleanup_state["auto_donor"] = donor_path

    # Step 1: Structural ops via insert.py --preserve-calcpr (preserves all OOXML <v> caches!)
    if ops:
        insert_mod = _load_module("_dalton_xlsx_insert", _locate_xlsx_script("insert.py"))
        op_cmd_map = {
            "insert_columns": "columns",
            "insert_rows": "rows",
            "delete_columns": "delete-columns",
            "delete_rows": "delete-rows",
        }
        for op in ops:
            kind = op.get("op")
            if kind not in op_cmd_map:
                raise ValueError(f"Unsupported structural op: {kind!r}")
            argv = [
                op_cmd_map[kind],
                str(donor_path),
                "--sheet",
                str(op["sheet"]),
                "--at",
                str(op["at"]),
                "--count",
                str(int(op.get("count", 1))),
                "--preserve-calcpr",
            ]
            if op.get("copy_style_from") is not None and not kind.startswith("delete_"):
                argv.extend(["--copy-style-from", str(op["copy_style_from"])])
            rep = insert_mod.execute(argv)
            if rep.get("status") != "success":
                raise RuntimeError(f"insert.py failed on {op}: {rep}")

    round_temp_files: list[str] = []
    if not donor_out and not staging:
        try:
            round_temp_files.append(donor_path.relative_to(ws_root).as_posix())
        except ValueError:
            round_temp_files.append(str(donor_path))

    coord_map: dict[str, Any] = {
        "schema_version": 1,
        "engine": "openpyxl",
        "ticker": tk,
        "run_id": norm_run_id,
        "baseline_path": str(base),
        "baseline_sha256": base_sha,
        "candidate_path": str(cand),
        "cache_donor_path": str(donor_path),
        "cache_donor_run_id": norm_run_id,
        "round_temp_files": round_temp_files,
        "round_temp_file_records": [
            {"path": p_str, "run_id": norm_run_id} for p_str in round_temp_files
        ],
        "ops": ops,
        "touched_cells": {},
        "touched_formula_cells": {},
        "added_period_cols": {},
        "rollover_actual_cols": {},
        "rollover_actual_cells": {},
        "recast_actual_cells": {},
        "added_rows": {},
        "consensus_snapshot_cells": {},
    }

    # Normalize declared period / rollover / row metadata
    added_period_cols: dict[str, list[str]] = {
        sh: [str(c).upper() for c in cols]
        for sh, cols in (plan.get("added_period_cols") or {}).items()
    }
    rollover_actual_cols: dict[str, list[str]] = {
        sh: [str(c).upper() for c in cols]
        for sh, cols in (plan.get("rollover_actual_cols") or {}).items()
    }
    added_rows: dict[str, list[int]] = {
        sh: [int(r) for r in rows]
        for sh, rows in (plan.get("added_rows") or {}).items()
    }
    coord_map["added_period_cols"] = added_period_cols
    coord_map["rollover_actual_cols"] = rollover_actual_cols
    coord_map["added_rows"] = added_rows

    # Build lookup of baseline subtotal/ratio rows, peer historical inputs, and formula cells mapped to new coords (§8.4)
    subtotal_rows_new: dict[str, set[int]] = defaultdict(set)
    row_is_ratio_new: dict[str, set[int]] = defaultdict(set)
    row_hist_input_kinds_new: dict[str, dict[int, set[str]]] = defaultdict(lambda: defaultdict(set))
    header_row_new: dict[str, int] = {}
    base_formula_cells_new: dict[str, dict[str, str]] = defaultdict(dict)
    for sh_name, sh_data in (fp.get("sheets") or {}).items():
        sh_axis = sh_data.get("period_axis") or {}
        sh_cols = sh_axis.get("columns") or {}
        base_hdr_r = int(sh_axis.get("header_row") or 1)
        mapped_hdr = map_coord(coord_map, sh_name, base_hdr_r, 1)
        header_row_new[sh_name] = mapped_hdr[0] if mapped_hdr is not None else base_hdr_r
        row_has_explicit_kinds: set[int] = set()
        for row_s, rmeta in (sh_data.get("line_item_map") or {}).items():
            old_r = int(row_s)
            mapped = map_coord(coord_map, sh_name, old_r, 1)
            if mapped is None:
                continue
            new_r = mapped[0]
            if rmeta.get("is_subtotal_or_ratio"):
                subtotal_rows_new[sh_name].add(new_r)
            if (
                rmeta.get("row_type") == "ratio"
                or rmeta.get("formula_hint_type") == "ratio"
                or rmeta.get("has_ratio_formula")
                or (rmeta.get("num_fmt") and model_fingerprint._RATIO_FMT_RE.search(str(rmeta["num_fmt"])))
            ):
                row_is_ratio_new[sh_name].add(new_r)
            if "hist_actual_input_kinds" in rmeta:
                row_has_explicit_kinds.add(old_r)
                for k in rmeta.get("hist_actual_input_kinds") or ():
                    row_hist_input_kinds_new[sh_name][new_r].add(str(k))
        for old_coord, bcell in (sh_data.get("cells") or {}).items():
            if bcell.get("category") == "formula":
                f_str = str(bcell.get("formula") or "")
                nc = map_coord_str(coord_map, sh_name, old_coord)
                if nc:
                    base_formula_cells_new[sh_name][nc.upper()] = f_str
                    if model_fingerprint.is_ratio_formula(f_str):
                        row_is_ratio_new[sh_name].add(coordinate_from_string(nc.upper())[1])
            elif bcell.get("category") == "input":
                oc_s, or_i = coordinate_from_string(str(old_coord).upper())
                if or_i in row_has_explicit_kinds:
                    continue
                cmeta = sh_cols.get(oc_s)
                if cmeta and cmeta.get("kind") in ("annual", "quarter") and not cmeta.get("is_forecast"):
                    nf = str((bcell.get("role_norm") or {}).get("num_fmt") or "")
                    if not model_fingerprint._RATIO_FMT_RE.search(nf):
                        mapped = map_coord(coord_map, sh_name, or_i, 1)
                        if mapped is not None and mapped[0] not in row_is_ratio_new[sh_name]:
                            row_hist_input_kinds_new[sh_name][mapped[0]].add(str(cmeta["kind"]))

    # Step 2: Prefer gridcraft-cli for cell value/formula writes on the post-insert donor;
    # fall back to P0 openpyxl path. All structural ops & copy_style_from were already applied
    # to donor_path in Step 1 via insert.py.
    editing_tmp = cand.with_name(f".{cand.stem}.{edit_uid}.editing.tmp.xlsx")
    if _cleanup_state is not None:
        _cleanup_state["editing_tmp"] = editing_tmp

    def _resolve_note_col_idx(sh_name: str, raw_note_col: Any) -> int | None:
        if raw_note_col is not None:
            return (
                column_index_from_string(str(raw_note_col))
                if isinstance(raw_note_col, str) and not str(raw_note_col).isdigit()
                else int(raw_note_col)
            )
        base_note_col = (
            fp.get("sheets", {})
            .get(sh_name, {})
            .get("period_axis", {})
            .get("source_note_col")
        )
        if base_note_col is not None:
            base_nc_i = (
                column_index_from_string(str(base_note_col))
                if isinstance(base_note_col, str) and not str(base_note_col).isdigit()
                else int(base_note_col)
            )
            mapped_note = map_coord(coord_map, sh_name, 1, base_nc_i)
            if mapped_note is not None:
                return mapped_note[1]
        return None

    for edit in plan.get("cell_edits") or []:
        e_sh_check = str(edit.get("sheet") or "")
        if known_sheets and e_sh_check not in known_sheets:
            raise ValueError(f"Unknown sheet in cell_edits: {e_sh_check!r}")

    touched_cells: dict[str, set[str]] = {}
    touched_formulas: dict[str, set[str]] = {}
    rollover_actual_cells: dict[str, set[str]] = {}
    recast_actual_cells: dict[str, set[str]] = {}
    consensus_snap_cells: dict[str, set[str]] = {}
    edited_cell_flags: dict[tuple[str, str], bool] = {}
    collected_source_notes: dict[str, str] = {}
    sheet_disclosure_notes: dict[str, list[str]] = {}

    gridcraft_bin = find_gridcraft_cli()
    req_edit_engine = str(plan.get("edit_engine") or "auto").strip().lower()
    # Plans with sheet-level style copy ops (e.g. clone_columns) require openpyxl and add sheets
    # to modified_sheets even without cell writes; route the whole round through P0 openpyxl.
    has_sheet_style_ops = bool(plan.get("clone_columns"))
    want_gridcraft = bool(gridcraft_bin) and req_edit_engine != "openpyxl" and not has_sheet_style_ops
    used_gridcraft = False
    gridcraft_warnings: list[str] = []
    gc_changelog_written: tuple[str, list[str]] | None = None

    if want_gridcraft and gridcraft_bin is not None:
        gc_cell_writes: list[tuple[str, str, Any]] = []
        for edit in plan.get("cell_edits") or []:
            sh = str(edit["sheet"])
            coord = str(edit["cell"]).upper()
            gc_cell_writes.append((sh, coord, edit.get("value")))
            if edit.get("note") is not None:
                _, row_i = coordinate_from_string(coord)
                nc_i = _resolve_note_col_idx(sh, edit.get("note_col"))
                if nc_i is not None:
                    gc_cell_writes.append((sh, f"{get_column_letter(nc_i)}{row_i}", str(edit["note"])))
        changelog = plan.get("changelog_entry")
        if isinstance(changelog, dict):
            base_sheet_names = [str(s["name"]) for s in (fp.get("sheet_order") or []) if s.get("name")]
            rm_name_existing = model_fingerprint.find_changelog_sheet(base_sheet_names)
            if rm_name_existing is not None:
                wb_rm_probe = openpyxl.load_workbook(donor_path, read_only=True, data_only=False)
                try:
                    next_r_gc = (wb_rm_probe[rm_name_existing].max_row or 0) + 1
                finally:
                    wb_rm_probe.close()
                entry_date_gc = (
                    str(changelog.get("date") or "").strip()
                    or datetime.now(timezone.utc).strftime("%Y-%m-%d")
                )
                vals_row_gc = [
                    changelog.get("version", cand.stem),
                    entry_date_gc,
                    changelog.get("baseline", base.name),
                    changelog.get("summary", ""),
                    changelog.get("drivers", ""),
                    changelog.get("consensus_rationale", ""),
                ]
                cl_coords: list[str] = []
                for idx, v in enumerate(vals_row_gc, start=1):
                    if v != "" or idx <= 4:
                        cl_coord = f"{get_column_letter(idx)}{next_r_gc}"
                        gc_cell_writes.append((rm_name_existing, cl_coord, v))
                        cl_coords.append(cl_coord)
                gc_changelog_written = (rm_name_existing, cl_coords)

        gc_commands = _build_gridcraft_commands(cell_writes=gc_cell_writes)
        if gc_commands:
            try:
                gc_res = run_gridcraft_script(
                    gridcraft_bin,
                    donor_path,
                    editing_tmp,
                    gc_commands,
                    timeout=int(recalc_timeout),
                )
                if (
                    int(gc_res.get("returncode", 1)) == 0
                    and editing_tmp.is_file()
                    and model_readable.check_workbook_readable(editing_tmp)[0]
                ):
                    used_gridcraft = True
                    gridcraft_warnings = list(gc_res.get("warnings") or [])
                    coord_map["engine"] = "gridcraft"
                else:
                    editing_tmp.unlink(missing_ok=True)
                    gc_changelog_written = None
            except (OSError, subprocess.SubprocessError):
                editing_tmp.unlink(missing_ok=True)
                gc_changelog_written = None
        else:
            gc_changelog_written = None

    if not used_gridcraft:
        shutil.copyfile(donor_path, editing_tmp)

    needs_openpyxl_save = False
    wb = openpyxl.load_workbook(editing_tmp, data_only=False)
    try:
        # Optional column style cloning for appended period columns
        for clone_spec in plan.get("clone_columns") or []:
            sh = clone_spec["sheet"]
            ws = wb[sh]
            src_c = (
                column_index_from_string(str(clone_spec["src_col"]))
                if isinstance(clone_spec["src_col"], str) and not str(clone_spec["src_col"]).isdigit()
                else int(clone_spec["src_col"])
            )
            dst_c = (
                column_index_from_string(str(clone_spec["dst_col"]))
                if isinstance(clone_spec["dst_col"], str) and not str(clone_spec["dst_col"]).isdigit()
                else int(clone_spec["dst_col"])
            )
            model_style.clone_period_column_style(ws, src_c, dst_c)
            needs_openpyxl_save = True

        for edit in plan.get("cell_edits") or []:
            sh = edit["sheet"]
            if sh not in wb.sheetnames:
                raise ValueError(f"Unknown sheet in cell_edits: {sh!r}")
            ws = wb[sh]
            coord = str(edit["cell"]).upper()
            col_s, row_i = coordinate_from_string(coord)
            cell = ws[coord]

            if not used_gridcraft:
                new_val = edit.get("value")
                cell.value = new_val
                needs_openpyxl_save = True

            if edit.get("style_from"):
                src_cell = ws[str(edit["style_from"]).upper()]
                _clone_cell_style(src_cell, cell)
                hdr_r_sh = header_row_new.get(sh, 1)
                if (
                    col_s.upper() == "A"
                    and src_cell.column == 1
                    and model_style.is_section_header_row(ws, src_cell.row, header_row=hdr_r_sh)
                    and model_style.is_section_header_row(ws, row_i, header_row=hdr_r_sh)
                ):
                    model_style.fill_section_row(ws, row_i, src_cell=cell, skip_col=1)
                needs_openpyxl_save = True
            elif edit.get("style_role"):
                model_style.apply_cell_style(
                    cell,
                    str(edit["style_role"]),
                    is_percent=bool(edit.get("is_percent", False)),
                    is_total=bool(edit.get("is_total", False)),
                    is_link=bool(edit.get("is_link", False)),
                    is_ratio=bool(edit.get("is_ratio", False)),
                )
                needs_openpyxl_save = True

            touched_cells.setdefault(sh, set()).add(coord)
            edited_cell_flags[(sh, coord)] = bool(edit.get("is_consensus_snapshot"))

            if edit.get("note") is not None:
                nc_i = _resolve_note_col_idx(sh, edit.get("note_col"))
                note_s = str(edit["note"]).strip()
                if note_s:
                    collected_source_notes[f"{sh}!{coord}"] = note_s
                    if note_s.startswith(("<", "＜")) and _DISCLOSURE_SOURCE_NOTE_RE.search(note_s):
                        notes_for_sh = sheet_disclosure_notes.setdefault(sh, [])
                        if note_s not in notes_for_sh:
                            notes_for_sh.append(note_s)
                if nc_i is not None:
                    ncell = ws.cell(row_i, nc_i)
                    if not used_gridcraft:
                        ncell.value = str(edit["note"])
                    model_style.apply_cell_style(ncell, "source_note")
                    needs_openpyxl_save = True
                    touched_cells.setdefault(sh, set()).add(f"{get_column_letter(nc_i)}{row_i}")

        # Classify touched formulas, consensus snapshots, source notes, rollover_actual_cells,
        # and recast_actual_cells using POST-EDIT final cell values & headers.
        prior_recast_mapped: dict[str, set[str]] = defaultdict(set)
        if prior_coord_map is not None:
            for p_sh, p_coords in (prior_coord_map.get("recast_actual_cells") or {}).items():
                for p_c in p_coords or ():
                    mc = map_coord_str(coord_map, p_sh, str(p_c)) if ops else str(p_c).upper()
                    if mc:
                        prior_recast_mapped[p_sh].add(mc.upper())

        for (sh, coord), is_cons_snap in edited_cell_flags.items():
            ws = wb[sh]
            cell = ws[coord]
            final_val = cell.value
            if isinstance(final_val, str) and final_val.startswith("="):
                touched_formulas.setdefault(sh, set()).add(coord)
                continue
            if is_cons_snap:
                consensus_snap_cells.setdefault(sh, set()).add(coord)
                continue
            if isinstance(final_val, str):
                val_s = final_val.strip()
                if val_s.startswith(("<", "＜")) and len(val_s) > 1:
                    collected_source_notes[f"{sh}!{coord}"] = val_s
                    if _DISCLOSURE_SOURCE_NOTE_RE.search(val_s):
                        notes_for_sh = sheet_disclosure_notes.setdefault(sh, [])
                        if val_s not in notes_for_sh:
                            notes_for_sh.append(val_s)
                continue
            if not (isinstance(final_val, (int, float)) and not isinstance(final_val, bool)):
                continue
            col_s, row_i = coordinate_from_string(coord)
            col_u = col_s.upper()
            hdr_r = header_row_new.get(sh, 1)
            if row_i <= hdr_r:
                continue
            hdr_val = ws.cell(hdr_r, column_index_from_string(col_u)).value
            edited_col_meta = model_fingerprint.parse_period_header(hdr_val)
            if edited_col_meta is None:
                continue
            col_kind = edited_col_meta.get("kind")
            if col_kind not in ("annual", "quarter") or edited_col_meta.get("is_forecast"):
                continue
            cell_nf = str(cell.number_format or "")
            base_f = base_formula_cells_new.get(sh, {}).get(coord)
            is_ratio = (
                (row_i in row_is_ratio_new.get(sh, set()))
                or bool(model_fingerprint._RATIO_FMT_RE.search(cell_nf))
                or model_fingerprint.is_ratio_formula(base_f)
            )
            row_kinds = row_hist_input_kinds_new.get(sh, {}).get(row_i, set())
            has_peer_hist_input = (not is_ratio) and (col_kind in row_kinds)
            if col_u in rollover_actual_cols.get(sh, ()):
                row_lbl = model_fingerprint._row_label_text(ws, row_i)
                is_sub = is_ratio or (
                    not has_peer_hist_input
                    and (
                        (row_i in subtotal_rows_new.get(sh, set()))
                        or model_fingerprint.is_subtotal_or_ratio_row(row_lbl, num_fmt=cell_nf)
                    )
                )
                if not is_sub:
                    rollover_actual_cells.setdefault(sh, set()).add(coord)
            elif (base_f is not None and has_peer_hist_input) or (
                not is_ratio and coord in prior_recast_mapped.get(sh, set())
            ):
                recast_actual_cells.setdefault(sh, set()).add(coord)

        # Changelog row append on README & Changelog / Change Log (auto-create at END if missing
        # so existing 0-based worksheet indices like localSheetId / activeTab never shift)
        changelog = plan.get("changelog_entry")
        if isinstance(changelog, dict):
            if used_gridcraft and gc_changelog_written is not None:
                rm_name_gc, cl_coords_gc = gc_changelog_written
                for cl_c in cl_coords_gc:
                    touched_cells.setdefault(rm_name_gc, set()).add(cl_c)
            else:
                rm_name = model_fingerprint.find_changelog_sheet(wb.sheetnames)
                if rm_name is None:
                    rm_name = "README & Changelog"
                    ws_rm = wb.create_sheet(rm_name)
                    rm_headers = (
                        "Version",
                        "Date",
                        "Baseline",
                        "Scope",
                        "Key Driver Changes & Rationale",
                        "Consensus Diff Rationale",
                    )
                    rm_widths = (18.0, 14.0, 28.0, 42.0, 48.0, 42.0)
                    for h_idx, (h_text, h_width) in enumerate(zip(rm_headers, rm_widths), start=1):
                        hdr_c = ws_rm.cell(1, h_idx, h_text)
                        model_style.apply_cell_style(hdr_c, "header")
                        hdr_c.alignment = openpyxl.styles.Alignment(horizontal="left", vertical="center")
                        ws_rm.column_dimensions[get_column_letter(h_idx)].width = h_width
                        touched_cells.setdefault(rm_name, set()).add(f"{get_column_letter(h_idx)}1")
                    model_style.set_freeze_panes(ws_rm, freeze_cell="A2")
                    next_r = 2
                else:
                    ws_rm = wb[rm_name]
                    next_r = ws_rm.max_row + 1
                entry_date = (
                    str(changelog.get("date") or "").strip()
                    or datetime.now(timezone.utc).strftime("%Y-%m-%d")
                )
                vals_row = [
                    changelog.get("version", cand.stem),
                    entry_date,
                    changelog.get("baseline", base.name),
                    changelog.get("summary", ""),
                    changelog.get("drivers", ""),
                    changelog.get("consensus_rationale", ""),
                ]
                for idx, v in enumerate(vals_row, start=1):
                    if v != "" or idx <= 4:
                        ws_rm.cell(next_r, idx, v)
                        touched_cells.setdefault(rm_name, set()).add(f"{get_column_letter(idx)}{next_r}")
                needs_openpyxl_save = True

        if needs_openpyxl_save:
            wb.save(editing_tmp)
    finally:
        wb.close()

    coord_map["mode"] = "build" if is_template_build else "update"
    coord_map["from_default_template"] = is_template_build
    coord_map["explicit_new_build"] = is_explicit_new_build

    # Merge ONLY sheets with actual cell writes (or clone_columns) from editing_tmp back into the
    # post-insert donor package so EVERY other sheet (including structural-op-only / added_period_cols-only
    # sheets and sheets with only prior recast_actual_cells) stays BYTE-FOR-BYTE identical to donor_path!
    modified_sheets: set[str] = {sh for sh, cs in touched_cells.items() if cs}
    for clone_spec in plan.get("clone_columns") or []:
        if clone_spec.get("sheet"):
            modified_sheets.add(str(clone_spec["sheet"]))
    if used_gridcraft or needs_openpyxl_save:
        model_xlsx_hooks.merge_edited_sheets_into_donor(
            donor_path,
            editing_tmp,
            editing_tmp,
            modified_sheets=modified_sheets,
            drop_calc_chain=used_gridcraft,
        )

    # Preserve exact <calcPr> from donor after merge
    _preserve_calcpr_from_donor(editing_tmp, donor_path)

    # Extend conditionalFormatting sqref for any appended rightmost period cols (§8.8 #3)
    for sh, cols in added_period_cols.items():
        _extend_cf_sqref_for_appended_cols(editing_tmp, sh, cols)

    # Preserve only freeze lines on modified sheets and position viewport near most recent quarter
    _normalize_modified_sheet_views(editing_tmp, modified_sheets, fp, coord_map)

    coord_map["touched_cells"] = {sh: sorted(cs) for sh, cs in sorted(touched_cells.items()) if cs}
    coord_map["touched_formula_cells"] = {sh: sorted(cs) for sh, cs in sorted(touched_formulas.items()) if cs}
    coord_map["rollover_actual_cells"] = {sh: sorted(cs) for sh, cs in sorted(rollover_actual_cells.items()) if cs}
    coord_map["recast_actual_cells"] = {sh: sorted(cs) for sh, cs in sorted(recast_actual_cells.items()) if cs}
    coord_map["consensus_snapshot_cells"] = {sh: sorted(cs) for sh, cs in sorted(consensus_snap_cells.items()) if cs}
    for sh_n, notes_list in sorted(sheet_disclosure_notes.items()):
        if notes_list:
            collected_source_notes[sh_n] = " ; ".join(notes_list)
    plan_source_notes = plan.get("source_notes")
    if isinstance(plan_source_notes, dict):
        for raw_k, raw_v in plan_source_notes.items():
            if isinstance(raw_k, str) and isinstance(raw_v, str) and raw_k.strip() and raw_v.strip():
                collected_source_notes[raw_k.strip()] = raw_v.strip()
    if collected_source_notes:
        coord_map["source_notes"] = dict(sorted(collected_source_notes.items()))

    # Restore untouched formula text when gridcraft only changed case/whitespace; surface other diffs per L14.
    if used_gridcraft:
        gc_f_res = model_xlsx_hooks.restore_untouched_formulas_from_donor(
            editing_tmp,
            donor_path,
            touched_cells=coord_map["touched_cells"],
            touched_formula_cells=coord_map["touched_formula_cells"],
        )
        gc_f_diffs = gc_f_res.get("diffs") or []
        if gc_f_diffs:
            for d_ent in gc_f_diffs[:10]:
                bf = str(d_ent.get("baseline_formula") or "")
                gf = str(d_ent.get("gridcraft_formula") or "")
                if len(bf) > 120:
                    bf = bf[:117] + "..."
                if len(gf) > 120:
                    gf = gf[:117] + "..."
                msg = (
                    f"gridcraft: 未触碰公式文本存在非大小写/空白差异 {d_ent['sheet']}!{d_ent['cell']}"
                    f"（母本 `{bf}` vs gridcraft `{gf}`）"
                )
                if msg not in gridcraft_warnings:
                    gridcraft_warnings.append(msg)
            if len(gc_f_diffs) > 10:
                extra_msg = f"gridcraft: 另有 {len(gc_f_diffs) - 10} 个未触碰公式格存在非大小写/空白文本差异（仅作提示）"
                if extra_msg not in gridcraft_warnings:
                    gridcraft_warnings.append(extra_msg)
    if gridcraft_warnings:
        coord_map["gridcraft_warnings"] = gridcraft_warnings

    keep_cache_spec = _build_keep_cache_spec(
        fp,
        coord_map,
        donor_path,
        tk,
        coord_map["touched_formula_cells"],
        touched_cells=coord_map["touched_cells"],
        editing_path=editing_tmp,
        engine=str(plan.get("calc_engine") or "libreoffice"),
        backfill_empty_formulas=is_template_build,
    )
    if spec_out is not None:
        sp = Path(spec_out).expanduser().resolve()
        sp.parent.mkdir(parents=True, exist_ok=True)
        sp.write_text(json.dumps(keep_cache_spec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Step 3: Atomic pre-publish donor cache restore (zero LibreOffice dependency!)
    recalc_mod = (
        recalc_mod_override
        if recalc_mod_override is not None
        else _load_module("_dalton_xlsx_recalc", _locate_xlsx_script("recalc.py"))
    )
    donor_restore_res = model_xlsx_hooks.restore_donor_cache(
        editing_tmp, keep_cache_spec, recalc_mod=recalc_mod
    )
    # For default-template builds, enable fullCalcOnLoad=1 BEFORE atomic publish so even if
    # LibreOffice recalculation times out / is killed mid-flight, the published workbook on disk
    # is already readable and prompts Excel to recalculate on open.
    if is_template_build and not skip_recalc:
        model_xlsx_hooks.set_full_calc_on_load(editing_tmp, True)

    ok_read_tmp, read_msg_tmp = model_readable.check_workbook_readable(editing_tmp)
    if not ok_read_tmp:
        raise ValueError(f"staged candidate workbook unreadable before publish: {read_msg_tmp} ({cand})")

    # Re-validate untouched prior recast_actual_cells against the final post-merge candidate workbook
    # (not the pre-merge gridcraft temp file) in case a column header turned forecast or value cleared.
    invalidated_prior_recast: dict[str, set[str]] = defaultdict(set)
    if prior_recast_mapped:
        wb_recast = openpyxl.load_workbook(editing_tmp, data_only=False)
        try:
            for p_sh, p_coords in prior_recast_mapped.items():
                if p_sh not in wb_recast.sheetnames:
                    invalidated_prior_recast[p_sh].update(p_coords)
                    continue
                ws_r = wb_recast[p_sh]
                hdr_r = header_row_new.get(p_sh, 1)
                for p_coord in p_coords:
                    if p_coord in touched_cells.get(p_sh, ()):
                        continue
                    p_val = ws_r[p_coord].value
                    if not (isinstance(p_val, (int, float)) and not isinstance(p_val, bool)):
                        invalidated_prior_recast[p_sh].add(p_coord)
                        continue
                    p_col, p_row = coordinate_from_string(p_coord)
                    if p_row <= hdr_r:
                        invalidated_prior_recast[p_sh].add(p_coord)
                        continue
                    p_hdr_meta = model_fingerprint.parse_period_header(
                        ws_r.cell(hdr_r, column_index_from_string(p_col.upper())).value
                    )
                    if (
                        p_hdr_meta is None
                        or p_hdr_meta.get("kind") not in ("annual", "quarter")
                        or p_hdr_meta.get("is_forecast")
                    ):
                        invalidated_prior_recast[p_sh].add(p_coord)
        finally:
            wb_recast.close()

    pre_recalc_sha = model_fingerprint.file_sha256(editing_tmp)
    cp_resolved = Path(coord_map_out).expanduser().resolve() if coord_map_out is not None else None

    if staging:
        # Intermediate staging file (e.g. <R>/model_dump/actuals_prefill.xlsx):
        # never writes into model/, never creates a publish receipt, and preserves original <calcPr>.
        ok_read, read_msg = model_readable.check_workbook_readable(editing_tmp)
        if not ok_read:
            editing_tmp.unlink(missing_ok=True)
            raise ValueError(f"staged prefill workbook unreadable: {read_msg} ({cand})")
        os.replace(editing_tmp, cand)
        if _cleanup_state is not None:
            _cleanup_state["editing_tmp"] = None
            _cleanup_state["published_receipt"] = True
        coord_map["run_id"] = norm_run_id
        coord_map["candidate_sha256"] = pre_recalc_sha
        coord_map["publish_receipt_path"] = None
        coord_map["donor_cache_restored"] = True
        coord_map["kept_cache_count"] = donor_restore_res.get("kept_cache_count", 0)
        coord_map["staging"] = True
        coord_map["actuals_prefill_applied"] = True
        coord_map["recalc_result"] = {
            "status": "skipped" if skip_recalc else "staging_deferred",
            "engine": "libreoffice",
            "donor_cache_restored": True,
            "kept_cache_count": donor_restore_res.get("kept_cache_count", 0),
        }
        if prior_coord_map is not None:
            coord_map = _merge_coord_maps(prior_coord_map, coord_map, invalidated_recast=invalidated_prior_recast)
            coord_map["run_id"] = norm_run_id
            coord_map["staging"] = True
            coord_map["actuals_prefill_applied"] = True
            coord_map["publish_receipt_path"] = None
        if cp_resolved is not None:
            cp_resolved.parent.mkdir(parents=True, exist_ok=True)
            tmp_cm = cp_resolved.with_name(f".{cp_resolved.name}.{edit_uid}.staging.tmp")
            tmp_cm.write_text(json.dumps(coord_map, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            os.replace(tmp_cm, cp_resolved)
        return {
            "status": "ok",
            "staging": True,
            "candidate_path": str(cand),
            "candidate_sha256": pre_recalc_sha,
            "run_id": norm_run_id,
            "publish_receipt_path": None,
            "baseline_path": str(coord_map.get("baseline_path") or base),
            "baseline_sha256": str(coord_map.get("baseline_sha256") or base_sha),
            "cache_donor_path": str(coord_map.get("cache_donor_path") or donor_path),
            "donor_cache_restored": True,
            "recalc_status": coord_map["recalc_result"]["status"],
            "recalc_result": coord_map["recalc_result"],
            "coord_map_path": str(cp_resolved) if cp_resolved is not None else None,
            "coord_map": coord_map,
        }

    pub_rcpt_expected = publish_receipt_path(cand)
    coord_map["run_id"] = norm_run_id
    coord_map["candidate_sha256"] = pre_recalc_sha
    coord_map["publish_receipt_path"] = str(pub_rcpt_expected)
    coord_map["donor_cache_restored"] = True
    coord_map["kept_cache_count"] = donor_restore_res.get("kept_cache_count", 0)
    coord_map["recalc_result"] = {"status": "pending"}
    pre_cm_sha = (
        model_fingerprint.file_sha256(cp_resolved)
        if (cp_resolved is not None and cp_resolved.is_file())
        else None
    )
    pre_cm_text: str | None = None
    pre_recalc_cm_sha: str | None = None
    pre_cm_temps: list[str] = list(coord_map.get("round_temp_files") or ())
    # Re-verify workspace modeling lock ownership right before writing receipts or
    # publishing the staged workbook so a run that lost its lease never writes.
    try:
        verify_modeling_lock_ownership(ws_root, norm_run_id)
    except ValueError:
        editing_tmp.unlink(missing_ok=True)
        raise

    cur_cm_obj: dict[str, Any] = (
        _merge_coord_maps(prior_coord_map, coord_map, invalidated_recast=invalidated_prior_recast)
        if prior_coord_map is not None
        else dict(coord_map)
    )
    cur_cm_obj["run_id"] = norm_run_id
    cur_cm_obj["candidate_sha256"] = pre_recalc_sha
    staged_init_cm: Path | None = None
    if cp_resolved is not None:
        cp_resolved.parent.mkdir(parents=True, exist_ok=True)
        pre_cm_temps = list(cur_cm_obj.get("round_temp_files") or ())
        pre_cm_text = json.dumps(cur_cm_obj, indent=2, ensure_ascii=False) + "\n"
        pre_recalc_cm_sha = _sha256_text(pre_cm_text)
        # Write the staged coord_map.json to disk BEFORE replacing either formal file
        # so the complete (workbook, coord_map.json) pair is persisted before any swap.
        staged_init_cm = cp_resolved.with_name(f".{cp_resolved.name}.{edit_uid}.init.staged.tmp")
        staged_init_cm.write_text(pre_cm_text, encoding="utf-8")
        # Write transition receipt & stage pending_transition BEFORE swapping cand/coord_map on disk
        # so any interruption during or right after in-place publish stays recoverable.
        if in_place:
            tr_in_place = record_candidate_transition(
                coord_map_path=cp_resolved,
                model_path=cand,
                op="in_place_publish",
                pre_model_sha256=base_sha,
                post_model_sha256=pre_recalc_sha,
                pre_coord_map_sha256=pre_cm_sha,
                post_coord_map_sha256=pre_recalc_cm_sha,
            )
            _stage_pending_transition_on_receipt(
                pub_rcpt=pub_rcpt_expected,
                op="in_place_publish",
                pre_model_sha256=base_sha,
                post_model_sha256=pre_recalc_sha,
                pre_coord_map_sha256=pre_cm_sha,
                post_coord_map_sha256=pre_recalc_cm_sha,
                transition_receipt_path=tr_in_place,
                edit_uid=edit_uid,
                staged_coord_map_path=staged_init_cm,
                staged_model_path=editing_tmp,
                workspace_root=ws_root,
            )

    try:
        _atomic_publish_workbook(
            editing_tmp,
            cand,
            in_place=in_place,
            workspace_root=ws_root,
            model_root=model_root,
            expected_in_place_sha256=base_sha if in_place else None,
        )
    except Exception:
        if staged_init_cm is not None:
            staged_init_cm.unlink(missing_ok=True)
        raise

    ok_read, read_msg = model_readable.check_workbook_readable(cand)
    if not ok_read:
        raise ValueError(f"published candidate workbook unreadable before recalc: {read_msg} ({cand})")

    # Atomically swap this round's pre-written coord_map.json BEFORE writing the publish receipt,
    # so a verified publish receipt guarantees both candidate and coord_map.json belong to this round.
    if cp_resolved is not None and staged_init_cm is not None:
        os.replace(staged_init_cm, cp_resolved)

    pub_rcpt = _write_publish_receipt(
        model_path=cand,
        workspace_root=ws_root,
        model_sha256=pre_recalc_sha,
        run_id=norm_run_id,
        ticker=tk,
        mode=coord_map["mode"],
        in_place=in_place,
        edit_uid=edit_uid,
        coord_map_path=cp_resolved,
        coord_map_sha256=pre_recalc_cm_sha,
        temp_files=pre_cm_temps,
    )
    if _cleanup_state is not None:
        _cleanup_state["published_receipt"] = True
        _cleanup_state["editing_tmp"] = None

    # Track the latest committed (workbook, coord_map) pair so EVERY subsequent swap —
    # including first save-as (in_place=False) recalc, skip-recalc, template calcPr, and
    # final coord_map finalize — writes BOTH staged files completely to disk BEFORE
    # replacing either formal file, records a recoverable pending_transition with the
    # staged coord_map path, and commits in strict order: cand -> coord_map -> receipt.
    cur_rcpt_model_sha: str = pre_recalc_sha
    cur_rcpt_cm_sha: str | None = pre_recalc_cm_sha

    def _stage_post_publish_transition(
        op_name: str,
        post_model_sha: str,
        *,
        staged_model_path: Path | None = None,
        post_cm_override: dict[str, Any] | None = None,
        recalc_note: str | None = None,
    ) -> tuple[Path | None, str | None, dict[str, Any]]:
        next_cm_obj = dict(post_cm_override) if post_cm_override is not None else dict(cur_cm_obj)
        next_cm_obj["run_id"] = norm_run_id
        next_cm_obj["candidate_sha256"] = post_model_sha
        if recalc_note is not None:
            next_cm_obj["recalc_result"] = {"status": recalc_note}
        staged_cm_path: Path | None = None
        next_cm_sha: str | None = None
        tr_p: Path | None = None
        if cp_resolved is not None:
            cp_resolved.parent.mkdir(parents=True, exist_ok=True)
            next_cm_text = json.dumps(next_cm_obj, indent=2, ensure_ascii=False) + "\n"
            next_cm_sha = _sha256_text(next_cm_text)
            staged_cm_path = cp_resolved.with_name(
                f".{cp_resolved.name}.{edit_uid}.{op_name}.staged.tmp"
            )
            staged_cm_path.write_text(next_cm_text, encoding="utf-8")
            tr_p = record_candidate_transition(
                coord_map_path=cp_resolved,
                model_path=cand,
                op=op_name,
                pre_model_sha256=cur_rcpt_model_sha,
                post_model_sha256=post_model_sha,
                pre_coord_map_sha256=cur_rcpt_cm_sha,
                post_coord_map_sha256=next_cm_sha,
            )
        _stage_pending_transition_on_receipt(
            pub_rcpt=pub_rcpt,
            op=op_name,
            pre_model_sha256=cur_rcpt_model_sha,
            post_model_sha256=post_model_sha,
            pre_coord_map_sha256=cur_rcpt_cm_sha,
            post_coord_map_sha256=next_cm_sha,
            transition_receipt_path=tr_p,
            edit_uid=edit_uid,
            staged_coord_map_path=staged_cm_path,
            staged_model_path=staged_model_path,
            workspace_root=ws_root,
        )
        return staged_cm_path, next_cm_sha, next_cm_obj

    def _commit_post_publish_transition(
        post_model_sha: str,
        staged_cm_path: Path | None,
        next_cm_sha: str | None,
        next_cm_obj: dict[str, Any],
    ) -> None:
        nonlocal cur_rcpt_model_sha, cur_rcpt_cm_sha, cur_cm_obj, pub_rcpt
        if cp_resolved is not None and staged_cm_path is not None:
            os.replace(staged_cm_path, cp_resolved)
        pub_rcpt = _write_publish_receipt(
            model_path=cand,
            workspace_root=ws_root,
            model_sha256=post_model_sha,
            run_id=norm_run_id,
            ticker=tk,
            mode=next_cm_obj.get("mode") or coord_map["mode"],
            in_place=in_place,
            edit_uid=edit_uid,
            coord_map_path=cp_resolved,
            coord_map_sha256=next_cm_sha,
            temp_files=list(next_cm_obj.get("round_temp_files") or ()),
        )
        cur_rcpt_model_sha = post_model_sha
        cur_rcpt_cm_sha = next_cm_sha
        cur_cm_obj = next_cm_obj

    # Step 4: Temp-copy LibreOffice recalculation & selective non-error merge
    full_calc_fallback = False
    if skip_recalc:
        # Non-template --skip-recalc: enable fullCalcOnLoad=1 on a staged copy first so
        # both staged files and pending_transition are on disk BEFORE replacing cand.
        staged_skip = cand.with_name(f".{cand.name}.{edit_uid}.skiprecalc.tmp")
        shutil.copyfile(cand, staged_skip)
        model_xlsx_hooks.set_full_calc_on_load(staged_skip, True)
        try:
            verify_modeling_lock_ownership(ws_root, norm_run_id)
        except ValueError:
            staged_skip.unlink(missing_ok=True)
            raise
        staged_skip_sha = model_fingerprint.file_sha256(staged_skip)
        if staged_skip_sha != cur_rcpt_model_sha:
            skip_cm_staged, skip_cm_sha, skip_cm_obj = _stage_post_publish_transition(
                "in_place_skip_recalc" if in_place else "save_as_skip_recalc",
                staged_skip_sha,
                staged_model_path=staged_skip,
                recalc_note="skipped",
            )
            os.replace(staged_skip, cand)
            _commit_post_publish_transition(staged_skip_sha, skip_cm_staged, skip_cm_sha, skip_cm_obj)
        else:
            staged_skip.unlink(missing_ok=True)
        full_calc_fallback = True
        recalc_res: dict[str, Any] = {
            "status": "skipped",
            "engine": "libreoffice",
            "donor_cache_restored": True,
            "kept_cache_count": donor_restore_res.get("kept_cache_count", 0),
            "full_calc_on_load_enabled": True,
        }
    else:
        recalc_swap_state: dict[str, Any] = {}

        def _before_recalc_swap(staged_path: Path) -> None:
            try:
                verify_modeling_lock_ownership(ws_root, norm_run_id)
            except ValueError:
                staged_path.unlink(missing_ok=True)
                raise
            staged_sha = model_fingerprint.file_sha256(staged_path)
            if staged_sha != cur_rcpt_model_sha:
                rc_cm_staged, rc_cm_sha, rc_cm_obj = _stage_post_publish_transition(
                    "in_place_recalc" if in_place else "save_as_recalc",
                    staged_sha,
                    staged_model_path=staged_path,
                    recalc_note="recalculated_pending_finalize",
                )
                recalc_swap_state["sha"] = staged_sha
                recalc_swap_state["cm_staged"] = rc_cm_staged
                recalc_swap_state["cm_sha"] = rc_cm_sha
                recalc_swap_state["cm_obj"] = rc_cm_obj

        def _after_recalc_swap() -> None:
            if recalc_swap_state:
                _commit_post_publish_transition(
                    recalc_swap_state["sha"],
                    recalc_swap_state["cm_staged"],
                    recalc_swap_state["cm_sha"],
                    recalc_swap_state["cm_obj"],
                )
                recalc_swap_state.clear()

        recalc_res = model_xlsx_hooks.recalculate_keep_cache(
            recalc_mod,
            cand,
            int(recalc_timeout),
            set(),
            keep_cache_spec,
            on_before_replace=_before_recalc_swap,
            on_after_replace=_after_recalc_swap,
        )
        # For default-template builds: if recalculation failed or left unmatched target formulas,
        # keep fullCalcOnLoad=1 so Excel recalculates immediately on open; if it succeeded cleanly,
        # restore the donor <calcPr>.
        if is_template_build:
            staged_post = cand.with_name(f".{cand.name}.{edit_uid}.postrecalc.tmp")
            shutil.copyfile(cand, staged_post)
            if recalc_res.get("status") in ("recalc_failed", "incomplete"):
                model_xlsx_hooks.set_full_calc_on_load(staged_post, True)
                full_calc_fallback = True
                recalc_res["full_calc_on_load_enabled"] = True
            else:
                _preserve_calcpr_from_donor(staged_post, donor_path)
                # Clear openpyxl's default fullCalcOnLoad="1" ONLY on explicit new builds
                # when LibreOffice itself succeeded; existing models, auto/unspecified, or
                # IronCalc recalculations keep donor <calcPr> unchanged.
                if (
                    is_explicit_new_build
                    and recalc_res.get("status") == "success"
                    and str(recalc_res.get("engine") or "").strip().lower() == "libreoffice"
                ):
                    model_xlsx_hooks.set_full_calc_on_load(staged_post, False)
            try:
                verify_modeling_lock_ownership(ws_root, norm_run_id)
            except ValueError:
                staged_post.unlink(missing_ok=True)
                raise
            post_post_sha = model_fingerprint.file_sha256(staged_post)
            if post_post_sha != cur_rcpt_model_sha:
                cp_cm_staged, cp_cm_sha, cp_cm_obj = _stage_post_publish_transition(
                    "in_place_calcpr" if in_place else "save_as_calcpr",
                    post_post_sha,
                    staged_model_path=staged_post,
                )
                os.replace(staged_post, cand)
                _commit_post_publish_transition(post_post_sha, cp_cm_staged, cp_cm_sha, cp_cm_obj)
            else:
                staged_post.unlink(missing_ok=True)

    cand_sha = model_fingerprint.file_sha256(cand)
    coord_map["run_id"] = norm_run_id
    coord_map["candidate_sha256"] = cand_sha
    coord_map["publish_receipt_path"] = str(pub_rcpt_expected)
    coord_map["donor_cache_restored"] = True
    coord_map["full_calc_on_load_enabled_on_recalc_failure"] = full_calc_fallback
    coord_map["full_calc_on_load_enabled_on_skip_recalc"] = bool(skip_recalc and full_calc_fallback)
    coord_map["kept_cache_count"] = recalc_res.get(
        "kept_cache_count", donor_restore_res.get("kept_cache_count", 0)
    )
    coord_map["recalc_result"] = recalc_res

    if prior_coord_map is not None:
        coord_map = _merge_coord_maps(prior_coord_map, coord_map, invalidated_recast=invalidated_prior_recast)
        coord_map["run_id"] = norm_run_id

    final_cm_staged, final_cm_sha, final_cm_obj = _stage_post_publish_transition(
        "in_place_finalize" if in_place else "save_as_finalize",
        cand_sha,
        post_cm_override=coord_map,
    )
    _commit_post_publish_transition(cand_sha, final_cm_staged, final_cm_sha, final_cm_obj)

    return {
        "status": "ok",
        "candidate_path": str(cand),
        "candidate_sha256": cand_sha,
        "run_id": norm_run_id,
        "publish_receipt_path": str(pub_rcpt),
        "baseline_path": str(coord_map.get("baseline_path") or base),
        "baseline_sha256": str(coord_map.get("baseline_sha256") or base_sha),
        "cache_donor_path": str(coord_map.get("cache_donor_path") or donor_path),
        "donor_cache_restored": True,
        "recalc_status": recalc_res.get("status"),
        "recalc_result": recalc_res,
        "coord_map_path": str(Path(coord_map_out).expanduser().resolve()) if coord_map_out else None,
        "coord_map": coord_map,
    }


_PRE_OPENPYXL_NAME_RE = re.compile(r"^\..+-pre-openpyxl-.+\.xlsx$", re.IGNORECASE)


def cleanup_receipt_temp_files(
    model_path: str | Path,
    *,
    workspace_dir: str | Path | None = None,
    expected_run_id: str | None = None,
) -> dict[str, Any]:
    """Delete ONLY regular ``model/.<TICKER>-pre-openpyxl-*.xlsx`` files listed in ``model_path``'s publish receipt ``temp_files``.

    Security invariants:
    - Validates the publish receipt itself is a regular file (not a symlink) bound to ``model_path``
      (matching ``run_id``, ``output_path``, and live ``output_sha256`` when recorded).
    - Validates every temp entry's parent directory is ``<workspace>/model`` (not a symlink escaping it)
      and rejects ``..`` segments or NUL bytes.
    - NEVER calls ``resolve()`` on the target filename and NEVER follows symlinks: uses ``os.lstat``
      and deletes only regular files at the original receipt path via ``os.unlink``.
    """
    mp_raw = Path(model_path).expanduser()
    if mp_raw.is_symlink():
        return {"status": "skipped", "reason": "model_path_is_symlink", "cleaned": []}
    mp = mp_raw.resolve()
    ws = Path(workspace_dir).expanduser().resolve() if workspace_dir else mp.parent.parent.resolve()
    model_dir_raw = ws / "model"
    if model_dir_raw.is_symlink() or not model_dir_raw.is_dir():
        return {"status": "skipped", "reason": "invalid_model_dir", "cleaned": []}
    model_dir = model_dir_raw.resolve()
    if mp.parent != model_dir:
        return {"status": "skipped", "reason": "model_outside_model_dir", "cleaned": []}

    # Candidate workbook MUST exist on disk as a readable regular file before deleting any temp files
    try:
        mp_st = os.lstat(mp)
    except OSError:
        return {"status": "skipped", "reason": "candidate_missing", "cleaned": []}
    if stat.S_ISLNK(mp_st.st_mode) or not stat.S_ISREG(mp_st.st_mode):
        return {"status": "skipped", "reason": "candidate_not_regular_file", "cleaned": []}
    try:
        live_mp_sha = hashlib.sha256(mp.read_bytes()).hexdigest().lower()
    except OSError:
        return {"status": "skipped", "reason": "candidate_unreadable", "cleaned": []}

    rcpt = publish_receipt_path(mp)
    try:
        rcpt_st = os.lstat(rcpt)
    except OSError:
        return {"status": "skipped", "reason": "no_publish_receipt", "cleaned": []}
    if stat.S_ISLNK(rcpt_st.st_mode) or not stat.S_ISREG(rcpt_st.st_mode):
        return {"status": "skipped", "reason": "invalid_publish_receipt_type", "cleaned": []}
    try:
        rdoc = json.loads(rcpt.read_text(encoding="utf-8"))
    except Exception:
        return {"status": "skipped", "reason": "unreadable_receipt", "cleaned": []}
    if not isinstance(rdoc, dict):
        return {"status": "skipped", "reason": "invalid_receipt", "cleaned": []}

    want_rid = _norm_opt_run_id(expected_run_id)
    rcpt_rid = _norm_opt_run_id(rdoc.get("run_id"))
    if want_rid is None:
        return {"status": "skipped", "reason": "expected_run_id_missing", "cleaned": []}
    if rcpt_rid is None:
        return {"status": "skipped", "reason": "receipt_run_id_missing", "cleaned": []}
    if rcpt_rid != want_rid:
        return {"status": "skipped", "reason": "run_id_mismatch", "cleaned": []}

    # Strictly require receipt to bind to current candidate path AND full live 64-hex SHA-256
    rcpt_out_path = rdoc.get("candidate_path") or rdoc.get("output_path")
    if not isinstance(rcpt_out_path, str) or not rcpt_out_path.strip():
        return {"status": "skipped", "reason": "receipt_output_path_missing", "cleaned": []}
    rop = Path(rcpt_out_path.strip())
    rop_resolved = rop.resolve() if rop.is_absolute() else (ws / rop).resolve()
    if rop_resolved != mp:
        return {"status": "skipped", "reason": "receipt_output_path_mismatch", "cleaned": []}

    rcpt_out_sha = str(
        rdoc.get("candidate_sha256")
        or rdoc.get("output_sha256")
        or rdoc.get("model_sha256")
        or ""
    ).strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", rcpt_out_sha):
        return {"status": "skipped", "reason": "receipt_output_sha_missing_or_invalid", "cleaned": []}
    if live_mp_sha != rcpt_out_sha:
        return {"status": "skipped", "reason": "receipt_output_sha_mismatch", "cleaned": []}

    raw_temps = rdoc.get("temp_files")
    if not isinstance(raw_temps, list) or not raw_temps:
        return {"status": "ok", "cleaned": []}

    cleaned: list[str] = []
    for raw_t in raw_temps:
        raw_p = raw_t.get("path") if isinstance(raw_t, dict) else raw_t
        if not isinstance(raw_p, str):
            continue
        p_str = raw_p.strip()
        if not p_str or "\x00" in p_str:
            continue
        cand_raw = Path(p_str)
        if ".." in cand_raw.parts:
            continue
        orig_path = cand_raw if cand_raw.is_absolute() else (ws / cand_raw)
        # Validate parent directory strictly equals <workspace>/model without following a symlinked parent
        parent_p = orig_path.parent
        try:
            if parent_p.is_symlink() or parent_p.resolve() != model_dir:
                continue
        except OSError:
            continue
        fname = orig_path.name
        if not fname or fname == mp.name or not _PRE_OPENPYXL_NAME_RE.match(fname):
            continue
        # Never follow symlinks: inspect original path with lstat and unlink only regular files
        try:
            st = os.lstat(orig_path)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            continue
        if mp_st is not None and (st.st_dev, st.st_ino) == (mp_st.st_dev, mp_st.st_ino):
            continue
        try:
            os.unlink(orig_path)
            cleaned.append(f"model/{fname}")
        except OSError:
            pass

    remaining_temps = _prune_receipt_temp_files_on_disk(rcpt, ws)
    return {"status": "ok", "cleaned": sorted(set(cleaned)), "remaining_temp_files": remaining_temps}


def cleanup_round_artifacts(
    workspace_dir: str | Path,
    research_dir: str | Path,
    *,
    expected_run_id: str | None = None,
    manual: bool = False,
) -> dict[str, Any]:
    """Remove superseded intermediate versions and ``.<name>-pre-openpyxl-*.xlsx`` temp files from this round.

    Safety invariants:
    - Runs ONLY after full delivery verification succeeds (``model-verification.json`` has terminal
      ``pass`` or ``delivered_with_open_issues`` and ``final_model_path`` exists on disk
      with matching ``final_model_sha256``).
    - Operates strictly inside ``<workspace_dir>/model/``.
    - Respects per-temp-file creating ``run_id`` metadata and NEVER deletes ``final_model_path``,
      ``baseline_path``, or files belonging to other runs.
    """
    ws = Path(workspace_dir).expanduser().resolve()
    rdir = Path(research_dir).expanduser().resolve()
    model_dir = (ws / "model").resolve()
    dump_dir = rdir / "model_dump"
    ledger_path = dump_dir / "model-verification.json"

    if not ledger_path.is_file() or not model_dir.is_dir():
        return {"status": "skipped", "cleaned": []}
    try:
        ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    except Exception:
        return {"status": "skipped", "cleaned": []}
    if not isinstance(ledger, dict):
        return {"status": "skipped", "cleaned": []}

    final_status = str(ledger.get("final_status") or "").strip()
    if final_status not in ("pass", "delivered_with_open_issues"):
        return {"status": "skipped", "cleaned": []}

    want_run_id = _norm_opt_run_id(expected_run_id)
    ledger_run_id = _norm_opt_run_id(ledger.get("run_id"))
    if want_run_id is not None and ledger_run_id != want_run_id:
        return {"status": "skipped", "cleaned": []}
    if manual and want_run_id is None and ledger_run_id is not None:
        return {"status": "skipped", "cleaned": []}

    def _resolve_in_ws(raw: Any) -> Path | None:
        if not isinstance(raw, str) or not raw.strip():
            return None
        p = Path(raw.strip())
        return p.resolve() if p.is_absolute() else (ws / p).resolve()

    def _in_model_dir(p: Path) -> bool:
        try:
            p.relative_to(model_dir)
            return p.parent == model_dir or model_dir in p.parents
        except ValueError:
            return False

    final_p = _resolve_in_ws(ledger.get("final_model_path"))
    final_sha = str(ledger.get("final_model_sha256") or "").strip().lower()
    if final_p is None or not final_p.is_file() or not _in_model_dir(final_p) or not final_sha:
        return {"status": "skipped", "cleaned": []}
    if model_fingerprint.file_sha256(final_p).lower() != final_sha:
        return {"status": "skipped", "cleaned": []}

    protected: set[Path] = {final_p}
    base_p = _resolve_in_ws(ledger.get("baseline_path"))
    if base_p is not None:
        protected.add(base_p)

    # Protect every model version registered in the knowledge layer (data/models.json).
    # If data/models.json exists but cannot be parsed, fail closed for candidate deletions.
    knowledge_models_ok = True
    models_json_path = ws / "data" / "models.json"
    if models_json_path.is_file():
        try:
            models_doc = json.loads(models_json_path.read_text(encoding="utf-8"))
        except Exception:
            knowledge_models_ok = False
            models_doc = None
        if not isinstance(models_doc, dict):
            knowledge_models_ok = False
        else:
            for ver in models_doc.get("versions") or ():
                if isinstance(ver, dict):
                    vp = _resolve_in_ws(ver.get("path"))
                    if vp is not None:
                        protected.add(vp)

    # 1. Generate superseded candidate list strictly from THIS ledger's `rounds[]`
    #    (never scan `model/` for side publish receipts!), then verify each candidate's
    #    live SHA-256, publish receipt (`run_id`, path, hash), and knowledge-layer
    #    registration before scheduling deletion.
    superseded_candidates: set[Path] = set()
    temp_targets: set[Path] = set()

    def _collect_registered_temps(raw_items: Any, *, default_run_id: str | None) -> None:
        for raw_t in raw_items or ():
            if isinstance(raw_t, dict):
                item_rid = (
                    _norm_opt_run_id(raw_t.get("run_id"))
                    if "run_id" in raw_t
                    else default_run_id
                )
                if item_rid != ledger_run_id:
                    continue
                tp = _resolve_in_ws(raw_t.get("path"))
            else:
                if default_run_id != ledger_run_id:
                    continue
                tp = _resolve_in_ws(raw_t)
            if (
                tp is not None
                and tp not in protected
                and _in_model_dir(tp)
                and _PRE_OPENPYXL_NAME_RE.match(tp.name)
            ):
                temp_targets.add(tp)

    def _receipt_matches_file_sha(rdoc: dict[str, Any], target_sha: str) -> bool:
        r_sha = str(rdoc.get("candidate_sha256") or "").strip().lower()
        if r_sha == target_sha:
            return True
        pt = rdoc.get("pending_transition")
        if (
            isinstance(pt, dict)
            and str(pt.get("pre_model_sha256") or "").strip().lower() == r_sha
            and str(pt.get("post_model_sha256") or "").strip().lower() == target_sha
        ):
            return True
        return False

    def _load_verified_receipt(cp: Path, expected_sha: str) -> dict[str, Any] | None:
        rcpt = publish_receipt_path(cp)
        if not rcpt.is_file():
            return None
        try:
            rdoc = json.loads(rcpt.read_text(encoding="utf-8"))
        except Exception:
            return None
        if not isinstance(rdoc, dict):
            return None
        rcpt_rid = _norm_opt_run_id(rdoc.get("run_id"))
        if rcpt_rid != ledger_run_id:
            return None
        cand_raw = rdoc.get("candidate_path") or rdoc.get("candidate_abs_path")
        rcpt_cp = _resolve_in_ws(cand_raw)
        if rcpt_cp is None or rcpt_cp != cp:
            return None
        if not _receipt_matches_file_sha(rdoc, expected_sha):
            return None
        return rdoc

    # Collect temp files registered on the final candidate's own verified receipt
    final_rdoc = _load_verified_receipt(final_p, final_sha)
    if final_rdoc is not None:
        _collect_registered_temps(final_rdoc.get("temp_files"), default_run_id=ledger_run_id)

    raw_rounds = ledger.get("rounds")
    if knowledge_models_ok and isinstance(raw_rounds, list):
        for entry in raw_rounds:
            if not isinstance(entry, dict):
                continue
            # Entry must explicitly belong to THIS run (never delete legacy/cross-run rounds)
            if ledger_run_id is not None:
                if _norm_opt_run_id(entry.get("run_id")) != ledger_run_id:
                    continue
            else:
                if _norm_opt_run_id(entry.get("run_id")) is not None:
                    continue
            cp = _resolve_in_ws(entry.get("candidate_path"))
            if cp is None or cp in protected or not _in_model_dir(cp) or not cp.is_file():
                continue
            round_sha = str(entry.get("model_sha256") or "").strip().lower()
            if not re.fullmatch(r"[0-9a-f]{64}", round_sha):
                continue
            actual_sha = model_fingerprint.file_sha256(cp).lower()
            if actual_sha != round_sha:
                continue
            rdoc = _load_verified_receipt(cp, actual_sha)
            if rdoc is None:
                continue
            _collect_registered_temps(rdoc.get("temp_files"), default_run_id=ledger_run_id)
            superseded_candidates.add(cp)

    # 2. Collect explicitly registered .<name>-pre-openpyxl-*.xlsx temp files ONLY from
    #    this round's verified coord_map.json and ONLY entries created by ledger_run_id!
    coord_map_path = dump_dir / "coord_map.json"
    if coord_map_path.is_file():
        try:
            cm = json.loads(coord_map_path.read_text(encoding="utf-8"))
        except Exception:
            cm = None
        if isinstance(cm, dict):
            cm_cand_sha = str(cm.get("candidate_sha256") or "").strip().lower()
            cm_run_id = _norm_opt_run_id(cm.get("run_id"))
            cm_belongs_to_round = cm_cand_sha == final_sha and cm_run_id == ledger_run_id
            if cm_belongs_to_round:
                if isinstance(cm.get("round_temp_file_records"), list):
                    _collect_registered_temps(
                        cm.get("round_temp_file_records"),
                        default_run_id=None,
                    )
                else:
                    _collect_registered_temps(
                        cm.get("round_temp_files"),
                        default_run_id=cm_run_id,
                    )
                donor_rid = (
                    _norm_opt_run_id(cm.get("cache_donor_run_id"))
                    if "cache_donor_run_id" in cm
                    else cm_run_id
                )
                if donor_rid == ledger_run_id and cm.get("cache_donor_path"):
                    _collect_registered_temps(
                        [cm.get("cache_donor_path")],
                        default_run_id=donor_rid,
                    )

    # 3. Perform deletions strictly inside model/
    cleaned: list[str] = []

    def _unlink_safe(target: Path) -> None:
        if target in protected or not _in_model_dir(target) or not target.is_file():
            return
        try:
            target.unlink()
            try:
                cleaned.append(target.relative_to(ws).as_posix())
            except ValueError:
                cleaned.append(str(target))
        except OSError:
            pass

    for tp in sorted(temp_targets):
        _unlink_safe(tp)

    for sc in sorted(superseded_candidates):
        _unlink_safe(sc)
        rcpt_p = publish_receipt_path(sc).resolve()
        if rcpt_p != publish_receipt_path(final_p).resolve():
            _unlink_safe(rcpt_p)

    if final_rdoc is not None:
        _prune_receipt_temp_files_on_disk(publish_receipt_path(final_p), ws)

    return {"status": "ok", "cleaned": sorted(set(cleaned))}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Controlled in-place Excel model editor (modeling v2 §5.1)."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_next = sub.add_parser("next-path", help="Compute next model version output path")
    p_next.add_argument("--workspace-dir", required=True)
    p_next.add_argument("--ticker", required=True)
    p_next.add_argument("--baseline", default=None)
    p_next.add_argument("--naming-mode", default="auto", choices=["auto", "single_company", "sector_workbook"])

    p_apply = sub.add_parser("apply", help="Apply edit plan JSON to produce next candidate workbook")
    p_apply.add_argument("--baseline", required=True)
    p_apply.add_argument("--ticker", required=True)
    p_apply.add_argument("--plan", required=True, help="Path to edit plan JSON")
    p_apply.add_argument("--out", default=None)
    p_apply.add_argument("--workspace-dir", default=None)
    p_apply.add_argument("--fingerprint", default=None)
    p_apply.add_argument("--coord-map-out", default=None)
    p_apply.add_argument("--prior-coord-map", default=None)
    p_apply.add_argument("--in-place", action="store_true")
    p_apply.add_argument("--staging", action="store_true", help="Write intermediate prefill workbook under <research_dir>/model_dump/ without publish receipt or model/ version slot")
    p_apply.add_argument("--donor-out", default=None)
    p_apply.add_argument("--spec-out", default=None)
    p_apply.add_argument("--expected-baseline-sha256", default=None)
    p_apply.add_argument("--skip-recalc", action="store_true")
    p_apply.add_argument("--recalc-timeout", type=int, default=120)
    p_apply.add_argument("--mode", default="auto", choices=["auto", "build", "update"])
    p_apply.add_argument("--run-id", default=None)
    p_apply.add_argument("--progress-path", default=None)

    p_clean = sub.add_parser("cleanup", help="Clean up this round's temp and superseded model files after delivery")
    p_clean.add_argument("--workspace-dir", required=True)
    p_clean.add_argument("--research-dir", required=True)
    p_clean.add_argument("--expected-run-id", default=None)
    p_clean.add_argument("--manual", action="store_true")

    p_clean_tmp = sub.add_parser(
        "cleanup-temp-files",
        help="Delete only pre-openpyxl temp files listed in the candidate publish receipt temp_files",
    )
    p_clean_tmp.add_argument("--model", required=True)
    p_clean_tmp.add_argument("--workspace-dir", required=True)
    p_clean_tmp.add_argument("--expected-run-id", required=True)

    p_rec = sub.add_parser("recover", help="Recover an interrupted workbook/coord_map pair replacement")
    p_rec.add_argument("--model", required=True)
    p_rec.add_argument("--coord-map", default=None)
    p_rec.add_argument("--workspace-dir", default=None)

    args = parser.parse_args(argv)
    if args.cmd == "recover":
        res = recover_pending_transition(
            args.model,
            coord_map_path=args.coord_map,
            workspace_dir=args.workspace_dir,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("status") != "unrecoverable" else 1
    if args.cmd == "cleanup-temp-files":
        res = cleanup_receipt_temp_files(
            args.model,
            workspace_dir=args.workspace_dir,
            expected_run_id=args.expected_run_id,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "cleanup":
        res = cleanup_round_artifacts(
            args.workspace_dir,
            args.research_dir,
            expected_run_id=args.expected_run_id,
            manual=args.manual,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "next-path":
        out = next_model_output_path(
            args.workspace_dir,
            args.ticker,
            baseline_path=args.baseline,
            naming_mode=args.naming_mode,
        )
        print(json.dumps({"status": "ok", "next_path": str(out)}, ensure_ascii=False))
        return 0

    if args.cmd == "apply":
        plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
        fp = json.loads(Path(args.fingerprint).read_text(encoding="utf-8")) if args.fingerprint else None
        prior_cm = (
            json.loads(Path(args.prior_coord_map).read_text(encoding="utf-8"))
            if args.prior_coord_map and Path(args.prior_coord_map).is_file()
            else None
        )
        try:
            res = apply_edit_plan(
                baseline_path=args.baseline,
                ticker=args.ticker,
                plan=plan,
                output_path=args.out,
                workspace_dir=args.workspace_dir,
                fingerprint=fp,
                coord_map_out=args.coord_map_out,
                donor_out=args.donor_out,
                spec_out=args.spec_out,
                expected_baseline_sha256=args.expected_baseline_sha256,
                skip_recalc=args.skip_recalc,
                recalc_timeout=args.recalc_timeout,
                mode=args.mode,
                in_place=args.in_place,
                staging=args.staging,
                prior_coord_map=prior_cm,
                run_id=args.run_id,
                progress_path=args.progress_path,
            )
        except ValueError as exc:
            print(json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 1
        print(json.dumps({k: v for k, v in res.items() if k != "coord_map"}, indent=2, ensure_ascii=False))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
