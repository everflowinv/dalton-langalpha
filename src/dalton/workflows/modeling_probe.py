"""Deterministic host-side modeling candidate disk probe and error classification.

Replaces LLM-dispatched ``核验候选落盘`` probes with a server-driven, read-only
check directly against the workspace backend (publish receipt + SHA-256 +
readability), so a cooled-down or balance-exhausted subagent model can never
cause an already-written candidate workbook on disk to be discarded.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
import shlex
from pathlib import Path
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

_SHA_RE = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)

_HTTP_402_RE = re.compile(
    r"(?:(?:http|status(?:_code)?|error(?:[\s_]+code)?|code)\s*[:=#]?\s*402\b|\b402\s+payment\s+required\b)",
    re.IGNORECASE,
)

_QUOTA_ERROR_PATTERNS = (
    "balance exhausted",
    "usage balance exhausted",
    "out_of_credit",
    "insufficient_quota",
    "quota_exceeded",
    "quota exhausted",
    "quota reached",
    "plan_limit",
    "credit balance",
    "账户余额已用完",
    "订阅额度已用完",
    "配额已用完",
    "额度耗尽",
    "余额已用完",
)

_TIMEOUT_ERROR_PATTERNS = (
    "timed out",
    "timeout",
    "time limit",
    "超时",
)


def classify_workflow_error(status: str | None, error: str | None) -> str:
    """Classify a workflow child/dispatch failure into ``quota_exhausted``, ``timeout``, or ``other``."""
    st = str(status or "").strip().lower()
    err = str(error or "").strip().lower()
    if _HTTP_402_RE.search(err) or any(pat in err for pat in _QUOTA_ERROR_PATTERNS):
        return "quota_exhausted"
    if st == "timeout" or any(pat in err for pat in _TIMEOUT_ERROR_PATTERNS):
        return "timeout"
    return "other"


def _norm_rel_path(path: Any, workspace_dir: str = ".") -> str | None:
    if not isinstance(path, str):
        return None
    s = path.strip().replace("\\", "/")
    while s.startswith("./"):
        s = s[2:]
    w = str(workspace_dir or ".").strip().replace("\\", "/").rstrip("/")
    while w.startswith("./"):
        w = w[2:]
    if w and w != "." and s.startswith(w + "/"):
        s = s[len(w) + 1 :]
    while s.startswith("./"):
        s = s[2:]
    if not s or s.startswith("/"):
        return None
    parts = [p for p in s.split("/") if p]
    if any(p in (".", "..") for p in parts):
        return None
    return "/".join(parts)


def _valid_sha(val: Any) -> str | None:
    if isinstance(val, str) and _SHA_RE.fullmatch(val.strip()):
        return val.strip().lower()
    return None


def _publish_receipt_rel_path(candidate_rel: str) -> str:
    parent = posixpath.dirname(candidate_rel)
    base = posixpath.basename(candidate_rel)
    stem = base[:-5] if base.lower().endswith(".xlsx") else base
    rcpt = f".{stem}.publish-receipt.json"
    return posixpath.join(parent, rcpt) if parent else rcpt


def _workspace_cd(backend: Any) -> str:
    workspace_dir = getattr(backend, "workspace_dir", None)
    if workspace_dir:
        return f"cd {shlex.quote(str(workspace_dir))} && "
    return ""


_SANDBOX_PROBE_PY = r"""
import hashlib, json, pathlib, re, sys, zipfile

sys.path.insert(0, '.agents/skills/dalton-model/scripts')
try:
    import model_readable, model_fingerprint, model_edit
except Exception:
    model_readable = None
    model_fingerprint = None
    model_edit = None

p = pathlib.Path(sys.argv[1])
want_rid = sys.argv[2].strip() if len(sys.argv) > 2 else ''
prog_arg = sys.argv[3].strip() if len(sys.argv) > 3 else ''
disp_lbl = sys.argv[4].strip() if len(sys.argv) > 4 else ''
run_dir_arg = sys.argv[5].strip() if len(sys.argv) > 5 else ''
resumed_from_arg = sys.argv[6].strip() if len(sys.argv) > 6 else ''
tr_rcpt_arg = sys.argv[7].strip() if len(sys.argv) > 7 else ''
cm_arg = sys.argv[8].strip() if len(sys.argv) > 8 else ''

ex = p.is_file()
if ex:
    if model_readable is not None:
        ok, _msg = model_readable.check_workbook_readable(p)
    else:
        try:
            with zipfile.ZipFile(p, 'r') as zf:
                names = set(zf.namelist())
                ok = ('xl/workbook.xml' in names) and ('[Content_Types].xml' in names)
        except Exception:
            ok = False
else:
    ok = False

if ok:
    if model_fingerprint is not None:
        sha = model_fingerprint.file_sha256(p)
    else:
        h = hashlib.sha256()
        with p.open('rb') as fh:
            for chunk in iter(lambda: fh.read(65536), b''):
                h.update(chunk)
        sha = h.hexdigest()
else:
    sha = None

run_matched = None
receipt_rid = None
if want_rid:
    allowed_rids = {want_rid}
    if disp_lbl and (run_dir_arg or prog_arg):
        try:
            ws_root = pathlib.Path('.').resolve()
            rfrom = ''
            this_dir = None
            if run_dir_arg:
                this_dir = pathlib.Path(run_dir_arg)
                rfrom = resumed_from_arg
            elif prog_arg:
                pp = pathlib.Path(prog_arg)
                prog = json.loads(pp.read_text(encoding='utf-8')) if pp.is_file() else None
                prog_rid = str(prog.get('run_id') or '').strip() if isinstance(prog, dict) else ''
                if isinstance(prog, dict) and (not prog_rid or prog_rid == want_rid):
                    rfrom = str(prog.get('resumed_from') or '').strip()
                    run_dir_raw = str(prog.get('run_dir') or '').strip()
                    if run_dir_raw:
                        this_dir = pathlib.Path(run_dir_raw)
                    elif rfrom:
                        this_dir = pathlib.Path(rfrom).parent / want_rid
            if rfrom and this_dir is not None:
                safe_lbl = re.sub(r'[^0-9A-Za-z_\u4e00-\u9fff.-]+', '_', disp_lbl)[:80] or 'dispatch'
                jf = this_dir / 'journal' / f'{safe_lbl}.json'
                was_replayed = False
                if jf.is_file() and jf.resolve().is_relative_to(ws_root):
                    jd = json.loads(jf.read_text(encoding='utf-8'))
                    ds = jd.get('dispatches') if isinstance(jd, dict) else None
                    if isinstance(ds, list) and ds and isinstance(ds[-1], dict):
                        last = ds[-1]
                        was_replayed = bool(
                            last.get('status') == 'ok'
                            and isinstance(last.get('resumed_from'), str)
                            and last['resumed_from'].strip()
                        )
                if was_replayed:
                    cur_dir = rfrom
                    visited = set()
                    hops = 0
                    while cur_dir and hops < 32:
                        nd = cur_dir.strip().rstrip('/')
                        if not nd or nd in visited:
                            break
                        visited.add(nd)
                        hops += 1
                        dp = pathlib.Path(nd)
                        if not dp.is_dir() or not dp.resolve().is_relative_to(ws_root):
                            break
                        anc_rid = None
                        nxt = None
                        for meta_name, rid_k in (('resume.json', 'task_id'), ('status.json', 'run_id')):
                            mf = dp / meta_name
                            if mf.is_file():
                                try:
                                    md = json.loads(mf.read_text(encoding='utf-8'))
                                    if isinstance(md, dict):
                                        if not anc_rid and isinstance(md.get(rid_k), str) and md[rid_k].strip():
                                            anc_rid = md[rid_k].strip()
                                        if not nxt and isinstance(md.get('resumed_from'), str) and md['resumed_from'].strip():
                                            nxt = md['resumed_from'].strip()
                                except Exception:
                                    pass
                        if not anc_rid and dp.name:
                            anc_rid = dp.name
                        if anc_rid:
                            allowed_rids.add(anc_rid)
                        if not nxt and (dp / 'journal').is_dir():
                            for ajf in sorted((dp / 'journal').glob('*.json')):
                                try:
                                    ajd = json.loads(ajf.read_text(encoding='utf-8'))
                                    for ent in (ajd.get('dispatches') or []) if isinstance(ajd, dict) else []:
                                        if isinstance(ent, dict) and isinstance(ent.get('resumed_from'), str) and ent['resumed_from'].strip():
                                            nxt = ent['resumed_from'].strip()
                                            break
                                except Exception:
                                    continue
                                if nxt:
                                    break
                        cur_dir = nxt
        except Exception:
            pass
    run_matched = False
    coord_map_matched = None if not cm_arg else False
    if ok and sha:
        if model_edit is not None:
            rp = model_edit.publish_receipt_path(p)
        else:
            rp = p.with_name(f'.{p.stem}.publish-receipt.json')
        if rp.is_file():
            try:
                ws_root_tr = pathlib.Path('.').resolve()
                rd = json.loads(rp.read_text(encoding='utf-8'))
                receipt_rid = rd.get('run_id') if isinstance(rd, dict) else None
                r_sha = str(rd.get('candidate_sha256') or '').strip().lower() if isinstance(rd, dict) else ''
                r_abs = rd.get('candidate_abs_path') if isinstance(rd, dict) else None
                r_rel = str(rd.get('candidate_path') or '').lstrip('./') if isinstance(rd, dict) else ''
                path_ok = (r_rel == sys.argv[1].lstrip('./')) or (isinstance(r_abs, str) and pathlib.Path(r_abs).resolve() == p.resolve())
                cm_sha = None
                r_cm_sha = ''
                cm_meta_ok = True
                if cm_arg:
                    cm_meta_ok = False
                    cmp = pathlib.Path(cm_arg)
                    if cmp.is_file() and cmp.resolve().is_relative_to(ws_root_tr):
                        cm_raw = cmp.read_bytes()
                        cm_sha = hashlib.sha256(cm_raw).hexdigest().lower()
                        cm_doc = json.loads(cm_raw.decode('utf-8'))
                        r_cm_sha = str(rd.get('coord_map_sha256') or '').strip().lower() if isinstance(rd, dict) else ''
                        r_cm_rel = str(rd.get('coord_map_path') or '').lstrip('./') if isinstance(rd, dict) else ''
                        r_cm_abs = rd.get('coord_map_abs_path') if isinstance(rd, dict) else None
                        cm_path_ok = (r_cm_rel == cm_arg.lstrip('./')) or (isinstance(r_cm_abs, str) and pathlib.Path(r_cm_abs).resolve() == cmp.resolve())
                        cm_rid = str(cm_doc.get('run_id') or '').strip() if isinstance(cm_doc, dict) else ''
                        cm_cand_sha = str(cm_doc.get('candidate_sha256') or '').strip().lower() if isinstance(cm_doc, dict) else ''
                        cm_meta_ok = bool(
                            isinstance(cm_doc, dict)
                            and cm_rid in allowed_rids
                            and cm_path_ok
                            and cm_cand_sha == sha.lower()
                            and bool(re.fullmatch(r'[0-9a-f]{64}', r_cm_sha))
                        )
                sha_ok = (r_sha == sha.lower()) and (not cm_arg or (cm_meta_ok and r_cm_sha == cm_sha))
                if not sha_ok and r_sha and (not cm_arg or cm_meta_ok):
                    pt = rd.get('pending_transition') if isinstance(rd, dict) else None
                    if (
                        isinstance(pt, dict)
                        and str(pt.get('pre_model_sha256') or '').strip().lower() == r_sha
                        and str(pt.get('post_model_sha256') or '').strip().lower() == sha.lower()
                    ):
                        if not cm_arg:
                            sha_ok = True
                        else:
                            pt_pre_cm = str(pt.get('pre_coord_map_sha256') or '').strip().lower()
                            pt_post_cm = str(pt.get('post_coord_map_sha256') or '').strip().lower()
                            if (
                                bool(re.fullmatch(r'[0-9a-f]{64}', pt_pre_cm))
                                and bool(re.fullmatch(r'[0-9a-f]{64}', pt_post_cm))
                                and pt_pre_cm == r_cm_sha
                                and pt_post_cm == cm_sha
                            ):
                                sha_ok = True
                if not sha_ok and r_sha and (not cm_arg or cm_meta_ok):
                    tr_paths = []
                    if tr_rcpt_arg:
                        tr_paths.append(pathlib.Path(tr_rcpt_arg))
                    pt = rd.get('pending_transition') if isinstance(rd, dict) else None
                    if isinstance(pt, dict) and isinstance(pt.get('transition_receipt_path'), str) and pt['transition_receipt_path'].strip():
                        tr_paths.append(pathlib.Path(pt['transition_receipt_path'].strip()))
                    for trp in tr_paths:
                        if sha_ok:
                            break
                        try:
                            if not trp.is_file() or not trp.resolve().is_relative_to(ws_root_tr):
                                continue
                            tr_doc = json.loads(trp.read_text(encoding='utf-8'))
                            if not isinstance(tr_doc, dict):
                                continue
                            rec_name = str(tr_doc.get('model_name') or '').strip()
                            if rec_name and rec_name != p.name:
                                continue
                            raw_trs = tr_doc.get('transitions')
                            trs = [t for t in raw_trs if isinstance(t, dict)] if isinstance(raw_trs, list) else []
                            if not trs and tr_doc.get('pre_snapshot_model_sha256') and tr_doc.get('post_snapshot_model_sha256'):
                                trs = [{
                                    'pre_model_sha256': tr_doc.get('pre_snapshot_model_sha256'),
                                    'post_model_sha256': tr_doc.get('post_snapshot_model_sha256'),
                                    'pre_coord_map_sha256': tr_doc.get('pre_snapshot_coord_map_sha256') or tr_doc.get('pre_coord_map_sha256'),
                                    'post_coord_map_sha256': tr_doc.get('post_snapshot_coord_map_sha256') or tr_doc.get('post_coord_map_sha256'),
                                }]
                            if cm_arg:
                                frontier = {(r_sha, r_cm_sha)}
                                for t in trs:
                                    pre_m = str(t.get('pre_model_sha256') or '').strip().lower()
                                    post_m = str(t.get('post_model_sha256') or '').strip().lower()
                                    pre_cm = str(t.get('pre_coord_map_sha256') or '').strip().lower()
                                    post_cm = str(t.get('post_coord_map_sha256') or '').strip().lower()
                                    if not pre_m or not post_m or not pre_cm or not post_cm:
                                        continue
                                    adds = set()
                                    for fm, fcm in frontier:
                                        if fm == pre_m and fcm == pre_cm:
                                            adds.add((post_m, post_cm))
                                    frontier.update(adds)
                                if (sha.lower(), cm_sha) in frontier:
                                    sha_ok = True
                            else:
                                frontier = {r_sha}
                                for t in trs:
                                    pre_m = str(t.get('pre_model_sha256') or '').strip().lower()
                                    post_m = str(t.get('post_model_sha256') or '').strip().lower()
                                    if pre_m and pre_m in frontier and post_m:
                                        frontier.add(post_m)
                                if sha.lower() in frontier:
                                    sha_ok = True
                        except Exception:
                            continue
                if cm_arg:
                    coord_map_matched = bool(cm_meta_ok and sha_ok)
                run_matched = bool(receipt_rid in allowed_rids and sha_ok and path_ok and (not cm_arg or coord_map_matched))
            except Exception:
                run_matched = False
                if cm_arg:
                    coord_map_matched = False
else:
    coord_map_matched = None

print(json.dumps({
    'path': sys.argv[1],
    'exists': ex,
    'readable': bool(ok),
    'model_sha256': sha,
    'run_matched': run_matched,
    'receipt_run_id': receipt_rid,
    'coord_map_matched': coord_map_matched,
}))
""".strip()


async def _probe_via_local_fs(
    workspace_root: Path,
    *,
    norm: str,
    want_rid: str,
    prog_norm: str,
    disp_lbl: str,
    run_dir_norm: str,
    resumed_from_norm: str,
    tr_rcpt_norm: str,
    coord_map_norm: str = "",
) -> dict[str, Any]:
    """Direct local-filesystem fallback when ``backend`` exposes a local root without ``aexecute``."""
    import zipfile

    p = (workspace_root / norm).resolve()
    ex = p.is_file()
    ok = False
    sha: str | None = None
    if ex:
        try:
            with zipfile.ZipFile(p, "r") as zf:
                names = set(zf.namelist())
                ok = ("xl/workbook.xml" in names) and ("[Content_Types].xml" in names)
        except Exception:
            ok = False
        if ok:
            h = hashlib.sha256()
            with p.open("rb") as fh:
                for chunk in iter(lambda: fh.read(65536), b""):
                    h.update(chunk)
            sha = h.hexdigest()

    run_matched = False
    receipt_rid: str | None = None
    if want_rid and ok and sha:
        allowed_rids = {want_rid}
        if disp_lbl and (run_dir_norm or prog_norm):
            try:
                rfrom = resumed_from_norm
                this_dir = (workspace_root / run_dir_norm) if run_dir_norm else None
                if this_dir is None and prog_norm:
                    pp = workspace_root / prog_norm
                    prog = json.loads(pp.read_text(encoding="utf-8")) if pp.is_file() else None
                    prog_rid = str(prog.get("run_id") or "").strip() if isinstance(prog, dict) else ""
                    if isinstance(prog, dict) and (not prog_rid or prog_rid == want_rid):
                        rfrom = str(prog.get("resumed_from") or "").strip()
                        rd_raw = str(prog.get("run_dir") or "").strip()
                        if rd_raw:
                            this_dir = workspace_root / rd_raw
                        elif rfrom:
                            this_dir = (workspace_root / rfrom).parent / want_rid
                if rfrom and this_dir is not None:
                    safe_lbl = re.sub(r"[^0-9A-Za-z_\u4e00-\u9fff.-]+", "_", disp_lbl)[:80] or "dispatch"
                    jf = this_dir / "journal" / f"{safe_lbl}.json"
                    if jf.is_file() and jf.resolve().is_relative_to(workspace_root):
                        jd = json.loads(jf.read_text(encoding="utf-8"))
                        ds = jd.get("dispatches") if isinstance(jd, dict) else None
                        if (
                            isinstance(ds, list)
                            and ds
                            and isinstance(ds[-1], dict)
                            and ds[-1].get("status") == "ok"
                            and isinstance(ds[-1].get("resumed_from"), str)
                            and ds[-1]["resumed_from"].strip()
                        ):
                            cur_dir = rfrom
                            visited: set[str] = set()
                            hops = 0
                            while cur_dir and hops < 32:
                                nd = cur_dir.strip().rstrip("/")
                                if not nd or nd in visited:
                                    break
                                visited.add(nd)
                                hops += 1
                                dp = (workspace_root / nd).resolve()
                                if not dp.is_dir() or not dp.is_relative_to(workspace_root):
                                    break
                                anc_rid = None
                                nxt = None
                                for meta_name, rid_k in (("resume.json", "task_id"), ("status.json", "run_id")):
                                    mf = dp / meta_name
                                    if mf.is_file():
                                        try:
                                            md = json.loads(mf.read_text(encoding="utf-8"))
                                            if isinstance(md, dict):
                                                if not anc_rid and isinstance(md.get(rid_k), str) and md[rid_k].strip():
                                                    anc_rid = md[rid_k].strip()
                                                if not nxt and isinstance(md.get("resumed_from"), str) and md["resumed_from"].strip():
                                                    nxt = md["resumed_from"].strip()
                                        except Exception:
                                            pass
                                if not anc_rid and dp.name:
                                    anc_rid = dp.name
                                if anc_rid:
                                    allowed_rids.add(anc_rid)
                                if not nxt and (dp / "journal").is_dir():
                                    for ajf in sorted((dp / "journal").glob("*.json")):
                                        try:
                                            ajd = json.loads(ajf.read_text(encoding="utf-8"))
                                            for ent in (ajd.get("dispatches") or []) if isinstance(ajd, dict) else []:
                                                if (
                                                    isinstance(ent, dict)
                                                    and isinstance(ent.get("resumed_from"), str)
                                                    and ent["resumed_from"].strip()
                                                ):
                                                    nxt = ent["resumed_from"].strip()
                                                    break
                                        except Exception:
                                            continue
                                        if nxt:
                                            break
                                cur_dir = nxt
            except Exception:
                pass

        rp = workspace_root / _publish_receipt_rel_path(norm)
        coord_map_matched: bool | None = False if coord_map_norm else None
        if rp.is_file():
            try:
                rd = json.loads(rp.read_text(encoding="utf-8"))
                receipt_rid = rd.get("run_id") if isinstance(rd, dict) else None
                r_sha = str(rd.get("candidate_sha256") or "").strip().lower() if isinstance(rd, dict) else ""
                r_abs = rd.get("candidate_abs_path") if isinstance(rd, dict) else None
                r_rel = str(rd.get("candidate_path") or "").lstrip("./") if isinstance(rd, dict) else ""
                path_ok = (r_rel == norm) or (isinstance(r_abs, str) and Path(r_abs).resolve() == p)
                cm_sha: str | None = None
                r_cm_sha = ""
                cm_meta_ok = True
                if coord_map_norm:
                    cm_meta_ok = False
                    cmp = (workspace_root / coord_map_norm).resolve()
                    if cmp.is_file() and cmp.is_relative_to(workspace_root):
                        cm_raw = cmp.read_bytes()
                        cm_sha = hashlib.sha256(cm_raw).hexdigest().lower()
                        cm_doc = json.loads(cm_raw.decode("utf-8"))
                        r_cm_sha = (
                            str(rd.get("coord_map_sha256") or "").strip().lower()
                            if isinstance(rd, dict)
                            else ""
                        )
                        r_cm_rel = (
                            str(rd.get("coord_map_path") or "").lstrip("./")
                            if isinstance(rd, dict)
                            else ""
                        )
                        r_cm_abs = rd.get("coord_map_abs_path") if isinstance(rd, dict) else None
                        cm_path_ok = (r_cm_rel == coord_map_norm) or (
                            isinstance(r_cm_abs, str) and Path(r_cm_abs).resolve() == cmp
                        )
                        cm_rid = (
                            str(cm_doc.get("run_id") or "").strip()
                            if isinstance(cm_doc, dict)
                            else ""
                        )
                        cm_cand_sha = (
                            str(cm_doc.get("candidate_sha256") or "").strip().lower()
                            if isinstance(cm_doc, dict)
                            else ""
                        )
                        cm_meta_ok = bool(
                            isinstance(cm_doc, dict)
                            and cm_rid in allowed_rids
                            and cm_path_ok
                            and cm_cand_sha == sha.lower()
                            and _valid_sha(r_cm_sha) is not None
                        )
                sha_ok = (r_sha == sha.lower()) and (
                    not coord_map_norm or (cm_meta_ok and r_cm_sha == cm_sha)
                )
                pt = rd.get("pending_transition") if isinstance(rd, dict) else None
                if not sha_ok and r_sha and (not coord_map_norm or cm_meta_ok):
                    if (
                        isinstance(pt, dict)
                        and str(pt.get("pre_model_sha256") or "").strip().lower() == r_sha
                        and str(pt.get("post_model_sha256") or "").strip().lower() == sha.lower()
                    ):
                        if not coord_map_norm:
                            sha_ok = True
                        else:
                            pt_pre_cm = str(pt.get("pre_coord_map_sha256") or "").strip().lower()
                            pt_post_cm = str(pt.get("post_coord_map_sha256") or "").strip().lower()
                            if (
                                _valid_sha(pt_pre_cm) is not None
                                and _valid_sha(pt_post_cm) is not None
                                and pt_pre_cm == r_cm_sha
                                and pt_post_cm == cm_sha
                            ):
                                sha_ok = True
                if not sha_ok and r_sha and (not coord_map_norm or cm_meta_ok):
                    tr_paths: list[Path] = []
                    if tr_rcpt_norm:
                        tr_paths.append((workspace_root / tr_rcpt_norm).resolve())
                    if (
                        isinstance(pt, dict)
                        and isinstance(pt.get("transition_receipt_path"), str)
                        and pt["transition_receipt_path"].strip()
                    ):
                        tr_paths.append((workspace_root / pt["transition_receipt_path"].strip()).resolve())
                    for trp in tr_paths:
                        if sha_ok:
                            break
                        if not trp.is_file() or not trp.is_relative_to(workspace_root):
                            continue
                        tr_doc = json.loads(trp.read_text(encoding="utf-8"))
                        if not isinstance(tr_doc, dict):
                            continue
                        rec_name = str(tr_doc.get("model_name") or "").strip()
                        if rec_name and rec_name != p.name:
                            continue
                        raw_trs = tr_doc.get("transitions")
                        trs = [t for t in raw_trs if isinstance(t, dict)] if isinstance(raw_trs, list) else []
                        if (
                            not trs
                            and tr_doc.get("pre_snapshot_model_sha256")
                            and tr_doc.get("post_snapshot_model_sha256")
                        ):
                            trs = [
                                {
                                    "pre_model_sha256": tr_doc.get("pre_snapshot_model_sha256"),
                                    "post_model_sha256": tr_doc.get("post_snapshot_model_sha256"),
                                    "pre_coord_map_sha256": tr_doc.get("pre_snapshot_coord_map_sha256")
                                    or tr_doc.get("pre_coord_map_sha256"),
                                    "post_coord_map_sha256": tr_doc.get("post_snapshot_coord_map_sha256")
                                    or tr_doc.get("post_coord_map_sha256"),
                                }
                            ]
                        if coord_map_norm:
                            frontier_pairs = {(r_sha, r_cm_sha)}
                            for t in trs:
                                pre_m = str(t.get("pre_model_sha256") or "").strip().lower()
                                post_m = str(t.get("post_model_sha256") or "").strip().lower()
                                pre_cm = str(t.get("pre_coord_map_sha256") or "").strip().lower()
                                post_cm = str(t.get("post_coord_map_sha256") or "").strip().lower()
                                if not pre_m or not post_m or not pre_cm or not post_cm:
                                    continue
                                adds: set[tuple[str, str]] = set()
                                for fm, fcm in frontier_pairs:
                                    if fm == pre_m and fcm == pre_cm:
                                        adds.add((post_m, post_cm))
                                frontier_pairs.update(adds)
                            if cm_sha is not None and (sha.lower(), cm_sha) in frontier_pairs:
                                sha_ok = True
                        else:
                            frontier = {r_sha}
                            for t in trs:
                                pre_m = str(t.get("pre_model_sha256") or "").strip().lower()
                                post_m = str(t.get("post_model_sha256") or "").strip().lower()
                                if pre_m and pre_m in frontier and post_m:
                                    frontier.add(post_m)
                            if sha.lower() in frontier:
                                sha_ok = True
                if coord_map_norm:
                    coord_map_matched = bool(cm_meta_ok and sha_ok)
                run_matched = bool(
                    receipt_rid in allowed_rids
                    and sha_ok
                    and path_ok
                    and (not coord_map_norm or coord_map_matched)
                )
            except Exception:
                run_matched = False
                if coord_map_norm:
                    coord_map_matched = False
    else:
        coord_map_matched = False if (want_rid and coord_map_norm) else None

    return {
        "path": norm,
        "exists": ex,
        "readable": bool(ok),
        "model_sha256": sha,
        "run_matched": run_matched if want_rid else None,
        "receipt_run_id": receipt_rid,
        "coord_map_matched": coord_map_matched,
    }


async def probe_model_candidate(
    backend: Any,
    spec: dict[str, Any],
    *,
    last_dispatch_error: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministically verify a candidate workbook on disk (zero LLM subagents).

    Checks file existence, workbook readability, SHA-256 digest, and (when
    ``require_receipt`` is true) matching publish receipt ``run_id`` + SHA-256.
    """
    workspace_dir = str(spec.get("workspace_dir") or ".")
    norm = _norm_rel_path(spec.get("candidate_path"), workspace_dir)
    want_rid = str(spec.get("expected_run_id") or "").strip()
    require_receipt = bool(spec.get("require_receipt", True))
    prog_norm = _norm_rel_path(spec.get("progress_path"), workspace_dir) or ""
    disp_lbl = str(spec.get("dispatch_label") or "").strip()
    run_dir_norm = _norm_rel_path(spec.get("bound_run_dir"), workspace_dir) or ""
    resumed_from_norm = _norm_rel_path(spec.get("bound_resumed_from"), workspace_dir) or ""
    tr_rcpt_norm = _norm_rel_path(spec.get("transition_receipt_path"), workspace_dir) or ""
    coord_map_norm = _norm_rel_path(spec.get("coord_map_path"), workspace_dir) or ""

    base_out: dict[str, Any] = {
        "verified": False,
        "status": "unverified",
        "path": norm,
        "exists": False,
        "readable": False,
        "model_sha256": None,
        "run_matched": False,
        "receipt_run_id": None,
        "coord_map_matched": False if (require_receipt and coord_map_norm) else None,
        "error": None,
        "error_category": None,
        "dispatch_error": last_dispatch_error,
    }
    if not norm:
        return {**base_out, "verified": True, "status": "missing"}
    if require_receipt and not want_rid:
        return {
            **base_out,
            "verified": False,
            "status": "unverified",
            "error": "missing_run_id",
            "error_category": "other",
        }

    parsed: dict[str, Any] | None = None
    probe_error: str | None = None

    execute = getattr(backend, "aexecute", None)
    if callable(execute):
        cmd_args = " ".join(
            shlex.quote(a)
            for a in (
                norm,
                want_rid,
                prog_norm,
                disp_lbl,
                run_dir_norm,
                resumed_from_norm,
                tr_rcpt_norm,
                coord_map_norm,
            )
        )
        cmd = f"{_workspace_cd(backend)}python3 -c {shlex.quote(_SANDBOX_PROBE_PY)} {cmd_args}"
        try:
            resp = await execute(cmd)
            exit_code = int(getattr(resp, "exit_code", 1))
            output = str(getattr(resp, "output", "") or "").strip()
            if exit_code == 0 and output:
                # Parse the last JSON line in case of harmless stderr/stdout notices
                for line in reversed(output.splitlines()):
                    line = line.strip()
                    if line.startswith("{") and line.endswith("}"):
                        candidate_obj = json.loads(line)
                        if isinstance(candidate_obj, dict):
                            parsed = candidate_obj
                            break
                if parsed is None:
                    probe_error = f"unparseable probe output: {output[:200]}"
            else:
                probe_error = f"probe command exited with code {exit_code}: {output[:200]}"
        except Exception as exc:
            probe_error = f"{type(exc).__name__}: {exc}"
            logger.warning(
                "[modeling_probe] Deterministic backend probe failed",
                path=norm,
                error=probe_error,
            )
    else:
        ws_root_raw = getattr(backend, "workspace_dir", None) or getattr(backend, "root_dir", None)
        if ws_root_raw:
            try:
                parsed = await _probe_via_local_fs(
                    Path(str(ws_root_raw)).expanduser().resolve(),
                    norm=norm,
                    want_rid=want_rid,
                    prog_norm=prog_norm,
                    disp_lbl=disp_lbl,
                    run_dir_norm=run_dir_norm,
                    resumed_from_norm=resumed_from_norm,
                    tr_rcpt_norm=tr_rcpt_norm,
                    coord_map_norm=coord_map_norm,
                )
            except Exception as exc:
                probe_error = f"{type(exc).__name__}: {exc}"
        else:
            probe_error = "backend supports neither aexecute nor local workspace root"

    if parsed is None:
        return {
            **base_out,
            "verified": False,
            "status": "unverified",
            "error": probe_error or "probe failed",
            "error_category": classify_workflow_error(None, probe_error),
        }

    ex = bool(parsed.get("exists"))
    rd = ex and bool(parsed.get("readable"))
    sha = _valid_sha(parsed.get("model_sha256")) if rd else None
    run_matched = bool(want_rid and parsed.get("run_matched") is True)
    receipt_rid = (
        str(parsed.get("receipt_run_id")).strip()
        if isinstance(parsed.get("receipt_run_id"), str) and str(parsed.get("receipt_run_id")).strip()
        else None
    )
    return {
        "verified": True,
        "status": "missing" if not ex else ("readable" if (rd and sha) else "unreadable"),
        "path": norm,
        "exists": ex,
        "readable": bool(rd and sha),
        "model_sha256": sha,
        "run_matched": run_matched,
        "receipt_run_id": receipt_rid,
        "coord_map_matched": parsed.get("coord_map_matched"),
        "error": None,
        "error_category": None,
        "dispatch_error": last_dispatch_error,
    }
