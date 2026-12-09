"""Deterministic host-side modeling candidate disk probe and error classification.

Replaces LLM-dispatched ``核验候选落盘`` probes with a server-driven, read-only
check directly against the workspace backend (publish receipt + SHA-256 +
readability), so a cooled-down or balance-exhausted subagent model can never
cause an already-written candidate workbook on disk to be discarded.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import posixpath
import re
import shlex
from pathlib import Path
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

_SHA_RE = re.compile(r"^[0-9a-f]{64}$", re.IGNORECASE)
_MODEL_CHECK_META_RE = re.compile(r"<!--\s*model-check-meta:\s*(\{.*?\})\s*-->")
_CANDIDATE_SHA_FIELD_RE = re.compile(
    r"(?:^|\n)\s*(?:-\s*)?\*{0,2}(?:model_sha256|candidate_sha256)\*{0,2}\s*[：:]\s*`?([0-9a-f]{12,64})`?",
    re.IGNORECASE,
)
_CANDIDATE_FILE_SHA_RE = re.compile(
    r"(?:^|\n)\s*-\s*\*{0,2}候选文件\*{0,2}\s*[：:][^\n]*?sha256\s*[：:]\s*([0-9a-f]{12,64})",
    re.IGNORECASE,
)
_CONSENSUS_MODEL_LINE_RE = re.compile(
    r"(?:^|\n)\s*-\s*\*{0,2}Model\*{0,2}\s*[：:]\s*`[^`]+`\s*[\(（]\s*`?(?:sha256\s*[：:]\s*)?([0-9a-f]{12,64})`?\s*[\)）]",
    re.IGNORECASE,
)
MODEL_REPORT_BASENAMES: frozenset[str] = frozenset(
    {
        "model-check.md",
        "model-review-pack.md",
        "model-audit.md",
        "consensus-diff.md",
    }
)


def extract_report_candidate_sha(rel_path: str, text: str) -> str | None:
    """Strictly parse the candidate/model SHA-256 metadata field from a model report Markdown file.

    NEVER performs arbitrary substring matching (so a ``baseline_sha256`` mentioning the current
    candidate in an older ``model-check.md`` can never falsely satisfy candidate binding).
    """
    if not text:
        return None
    base = Path(str(rel_path or "")).name.lower()

    # 1. model-check.md structured HTML comment meta (takes precedence; excludes baseline_sha256)
    m_meta = _MODEL_CHECK_META_RE.search(text)
    if m_meta:
        try:
            parsed = json.loads(m_meta.group(1))
            if isinstance(parsed, dict):
                csha = str(parsed.get("candidate_sha256") or "").strip().lower()
                if re.fullmatch(r"[0-9a-f]{12,64}", csha):
                    return csha
        except Exception:
            pass

    # 2. Explicit candidate/model SHA header field (`- **model_sha256**: ...` or `- **candidate_sha256**: ...`)
    m_field = _CANDIDATE_SHA_FIELD_RE.search(text)
    if m_field:
        return m_field.group(1).strip().lower()

    # 3. `model-check.md` candidate file header line (`- **候选文件**：... (sha256: ...)`)
    m_cand = _CANDIDATE_FILE_SHA_RE.search(text)
    if m_cand:
        return m_cand.group(1).strip().lower()

    # 4. `consensus-diff.md` header line (`- Model: ... (<hex>)`)
    if base == "consensus-diff.md":
        m_cons = _CONSENSUS_MODEL_LINE_RE.search(text)
        if m_cons:
            return m_cons.group(1).strip().lower()

    return None


def report_matches_candidate_sha(rel_path: str, text: str, expected_sha: str) -> bool:
    """Return True iff the report's parsed candidate SHA field strictly matches ``expected_sha``."""
    want = str(expected_sha or "").strip().lower()
    if not _SHA_RE.match(want):
        return False
    found = extract_report_candidate_sha(rel_path, text)
    if not found:
        return False
    if len(found) == 64:
        return found == want
    base = Path(str(rel_path or "")).name.lower()
    if base == "consensus-diff.md" and len(found) >= 12:
        return want.startswith(found)
    return False


def _load_model_check_module() -> Any:
    import sys as _sys

    scripts_dir = str(
        Path(__file__).resolve().parents[3]
        / "plugins"
        / "dalton"
        / "skills"
        / "dalton-model"
        / "scripts"
    )
    if scripts_dir not in _sys.path:
        _sys.path.insert(0, scripts_dir)
    import model_check  # type: ignore[import-not-found]

    return model_check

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
import hashlib, json, os, pathlib, re, sys, zipfile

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
extra_opts = {}
if len(sys.argv) > 9 and sys.argv[9].strip():
    try:
        parsed_extra = json.loads(sys.argv[9])
        if isinstance(parsed_extra, dict):
            extra_opts = parsed_extra
    except Exception:
        extra_opts = {}

prior_m_sha = str(extra_opts.get('prior_model_sha256') or '').strip().lower()
prior_cm_sha = str(extra_opts.get('prior_coord_map_sha256') or '').strip().lower()
prior_rid = str(extra_opts.get('prior_receipt_run_id') or '').strip()
ledger_arg = str(extra_opts.get('ledger_path') or '').strip()
exp_m_sha = str(extra_opts.get('expected_model_sha256') or '').strip().lower()
exp_final_status = str(extra_opts.get('expected_final_status') or '').strip()
rem_arg = str(extra_opts.get('remaining_issues_path') or '').strip()

ws_root = pathlib.Path('.').resolve()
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

live_cm_sha = None
if cm_arg:
    try:
        _cmp0 = pathlib.Path(cm_arg)
        if _cmp0.is_file() and _cmp0.resolve().is_relative_to(ws_root):
            live_cm_sha = hashlib.sha256(_cmp0.read_bytes()).hexdigest().lower()
    except Exception:
        live_cm_sha = None

def _collect_resume_ancestors(start_dir):
    out = set()
    cur_dir = start_dir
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
            out.add(anc_rid)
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
    return out

def _norm_ws_rel(raw):
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip().replace('\\', '/')
    if s.startswith('/'):
        try:
            rp = pathlib.Path(s).resolve()
            if rp.is_relative_to(ws_root):
                return rp.relative_to(ws_root).as_posix()
        except Exception:
            pass
        return None
    while s.startswith('./'):
        s = s[2:]
    parts = [seg for seg in s.split('/') if seg]
    if not parts or any(seg in ('.', '..') for seg in parts):
        return None
    return '/'.join(parts)

run_matched = None
receipt_rid = None
unchanged_prior_pair = False
if want_rid:
    allowed_rids = {want_rid}
    rfrom = ''
    this_dir = None
    if run_dir_arg or prog_arg:
        try:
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
        except Exception:
            rfrom = ''
            this_dir = None
    resume_ancestors = _collect_resume_ancestors(rfrom) if rfrom else set()
    was_replayed = False
    if disp_lbl and rfrom and this_dir is not None:
        try:
            safe_lbl = re.sub(r'[^0-9A-Za-z_\u4e00-\u9fff.-]+', '_', disp_lbl)[:80] or 'dispatch'
            jf = this_dir / 'journal' / f'{safe_lbl}.json'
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
        except Exception:
            was_replayed = False
    has_prior_pair = bool(prior_m_sha or prior_cm_sha or prior_rid)
    if has_prior_pair:
        # Post-edit probe: only allow ancestor receipts when BOTH workbook and coord_map
        # hashes match the pre-edit recorded pair; any change requires current-run evidence.
        pair_matches = bool(
            ok
            and sha
            and bool(re.fullmatch(r'[0-9a-f]{64}', prior_m_sha))
            and sha.lower() == prior_m_sha
            and bool(cm_arg)
            and bool(re.fullmatch(r'[0-9a-f]{64}', prior_cm_sha))
            and live_cm_sha == prior_cm_sha
        )
        if pair_matches:
            if prior_rid and prior_rid in ({want_rid} | resume_ancestors):
                unchanged_prior_pair = True
                allowed_rids.add(prior_rid)
            elif not prior_rid and was_replayed and resume_ancestors:
                unchanged_prior_pair = True
                allowed_rids.update(resume_ancestors)
    elif was_replayed:
        allowed_rids.update(resume_ancestors)

    run_matched = False
    coord_map_matched = None if not cm_arg else False
    actuals_prefill_applied = None
    if ok and sha:
        if model_edit is not None:
            rp = model_edit.publish_receipt_path(p)
        else:
            rp = p.with_name(f'.{p.stem}.publish-receipt.json')
        if rp.is_file():
            try:
                ws_root_tr = ws_root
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
                        pt_rec = rd.get('pending_transition') if isinstance(rd, dict) else None
                        if (
                            receipt_rid in allowed_rids
                            and path_ok
                            and cm_path_ok
                            and isinstance(pt_rec, dict)
                            and str(pt_rec.get('pre_model_sha256') or '').strip().lower() == r_sha
                            and str(pt_rec.get('post_model_sha256') or '').strip().lower() == sha.lower()
                            and str(pt_rec.get('pre_coord_map_sha256') or '').strip().lower() == r_cm_sha
                            and cm_sha == r_cm_sha
                            and bool(re.fullmatch(r'[0-9a-f]{64}', str(pt_rec.get('post_coord_map_sha256') or '').strip().lower()))
                        ):
                            pt_post_cm_rec = str(pt_rec.get('post_coord_map_sha256') or '').strip().lower()
                            scm_cand = None
                            for k_scm in ('staged_coord_map_path', 'staged_coord_map_abs_path'):
                                raw_scm = pt_rec.get(k_scm)
                                if isinstance(raw_scm, str) and raw_scm.strip():
                                    raw_p = pathlib.Path(raw_scm.strip())
                                    if raw_p.is_symlink():
                                        scm_cand = None
                                        break
                                    res_p = raw_p.resolve()
                                    if res_p.is_file() and res_p.is_relative_to(ws_root_tr):
                                        scm_cand = res_p
                                        break
                            if scm_cand is not None:
                                try:
                                    scm_bytes = scm_cand.read_bytes()
                                    if hashlib.sha256(scm_bytes).hexdigest().lower() == pt_post_cm_rec:
                                        scm_doc = json.loads(scm_bytes.decode('utf-8'))
                                        if (
                                            isinstance(scm_doc, dict)
                                            and str(scm_doc.get('candidate_sha256') or '').strip().lower() == sha.lower()
                                            and str(scm_doc.get('run_id') or '').strip() in allowed_rids
                                        ):
                                            os.replace(scm_cand, cmp)
                                            cm_raw = cmp.read_bytes()
                                            cm_sha = hashlib.sha256(cm_raw).hexdigest().lower()
                                            live_cm_sha = cm_sha
                                            cm_doc = json.loads(cm_raw.decode('utf-8'))
                                except Exception:
                                    pass
                        cm_rid = str(cm_doc.get('run_id') or '').strip() if isinstance(cm_doc, dict) else ''
                        cm_cand_sha = str(cm_doc.get('candidate_sha256') or '').strip().lower() if isinstance(cm_doc, dict) else ''
                        if isinstance(cm_doc, dict):
                            actuals_prefill_applied = bool(cm_doc.get('actuals_prefill_applied'))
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

ledger_matched = None
ledger_run_id = None
ledger_final_status = None
ledger_final_model_path = None
ledger_final_model_sha256 = None
ledger_failed_stages = None
ledger_error = None
if ledger_arg:
    ledger_matched = False
    try:
        lp = pathlib.Path(ledger_arg)
        if not lp.is_file() or not lp.resolve().is_relative_to(ws_root):
            ledger_error = 'ledger_missing'
        else:
            ld = json.loads(lp.read_text(encoding='utf-8'))
            if not isinstance(ld, dict):
                ledger_error = 'ledger_invalid'
            else:
                raw_lrid = ld.get('run_id')
                ledger_run_id = raw_lrid.strip() if isinstance(raw_lrid, str) and raw_lrid.strip() else None
                ledger_final_status = str(ld.get('final_status') or '').strip() or None
                ledger_final_model_path = _norm_ws_rel(ld.get('final_model_path'))
                raw_lsha = str(ld.get('final_model_sha256') or '').strip().lower()
                ledger_final_model_sha256 = raw_lsha if re.fullmatch(r'[0-9a-f]{64}', raw_lsha) else None
                raw_lfs = ld.get('failed_stages')
                ledger_failed_stages = [str(s).strip() for s in raw_lfs if isinstance(s, str) and s.strip()] if isinstance(raw_lfs, list) else None
                want_cand_rel = _norm_ws_rel(sys.argv[1])
                if not ok or not sha:
                    ledger_error = 'candidate_unreadable'
                elif exp_m_sha and sha.lower() != exp_m_sha:
                    ledger_error = 'candidate_sha_changed'
                elif ledger_final_status not in ('pass', 'delivered_with_open_issues'):
                    ledger_error = 'ledger_status_not_deliverable'
                elif exp_final_status and ledger_final_status != exp_final_status:
                    ledger_error = 'ledger_status_mismatch'
                elif want_rid and ledger_run_id != want_rid:
                    ledger_error = 'ledger_run_id_mismatch'
                elif not want_cand_rel or ledger_final_model_path != want_cand_rel:
                    ledger_error = 'ledger_candidate_path_mismatch'
                elif not ledger_final_model_sha256 or ledger_final_model_sha256 != sha.lower():
                    ledger_error = 'ledger_model_sha_mismatch'
                else:
                    rem_ok = True
                    if ledger_final_status == 'delivered_with_open_issues':
                        rem_rel = _norm_ws_rel(ld.get('remaining_issues_path')) or _norm_ws_rel(rem_arg)
                        if not rem_rel:
                            rem_ok = False
                        else:
                            rp_rem = pathlib.Path(rem_rel)
                            rem_ok = bool(rp_rem.is_file() and rp_rem.resolve().is_relative_to(ws_root) and rp_rem.stat().st_size > 0)
                    if not rem_ok:
                        ledger_error = 'remaining_issues_missing'
                    else:
                        ledger_matched = True
    except Exception as exc:
        ledger_error = f'ledger_read_error:{type(exc).__name__}'

print(json.dumps({
    'path': sys.argv[1],
    'exists': ex,
    'readable': bool(ok),
    'model_sha256': sha,
    'coord_map_sha256': live_cm_sha,
    'run_matched': run_matched,
    'receipt_run_id': receipt_rid,
    'coord_map_matched': coord_map_matched,
    'actuals_prefill_applied': actuals_prefill_applied if (cm_arg and coord_map_matched) else None,
    'unchanged_prior_pair': unchanged_prior_pair,
    'ledger_matched': ledger_matched,
    'ledger_run_id': ledger_run_id,
    'ledger_final_status': ledger_final_status,
    'ledger_final_model_path': ledger_final_model_path,
    'ledger_final_model_sha256': ledger_final_model_sha256,
    'ledger_failed_stages': ledger_failed_stages,
    'ledger_error': ledger_error,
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
    prior_model_sha256: str = "",
    prior_coord_map_sha256: str = "",
    prior_receipt_run_id: str = "",
    ledger_norm: str = "",
    expected_model_sha256: str = "",
    expected_final_status: str = "",
    remaining_issues_norm: str = "",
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

    live_cm_sha: str | None = None
    if coord_map_norm:
        try:
            cmp0 = (workspace_root / coord_map_norm).resolve()
            if cmp0.is_file() and cmp0.is_relative_to(workspace_root):
                live_cm_sha = hashlib.sha256(cmp0.read_bytes()).hexdigest().lower()
        except Exception:
            live_cm_sha = None

    def _collect_ancestors(start_dir: str) -> set[str]:
        out: set[str] = set()
        cur_dir = start_dir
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
                out.add(anc_rid)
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
        return out

    def _norm_ws_rel(raw: Any) -> str | None:
        if not isinstance(raw, str) or not raw.strip():
            return None
        s = raw.strip().replace("\\", "/")
        if s.startswith("/"):
            try:
                rp = Path(s).resolve()
                if rp.is_relative_to(workspace_root):
                    return rp.relative_to(workspace_root).as_posix()
            except Exception:
                pass
            return None
        return _norm_rel_path(s, ".")

    run_matched = False
    receipt_rid: str | None = None
    unchanged_prior_pair = False
    if want_rid and ok and sha:
        allowed_rids = {want_rid}
        rfrom = resumed_from_norm
        this_dir = (workspace_root / run_dir_norm) if run_dir_norm else None
        if this_dir is None and prog_norm:
            try:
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
            except Exception:
                pass
        resume_ancestors = _collect_ancestors(rfrom) if rfrom else set()
        was_replayed = False
        if disp_lbl and rfrom and this_dir is not None:
            try:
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
                        was_replayed = True
            except Exception:
                was_replayed = False
        p_m = prior_model_sha256.strip().lower()
        p_cm = prior_coord_map_sha256.strip().lower()
        p_rid = prior_receipt_run_id.strip()
        has_prior_pair = bool(p_m or p_cm or p_rid)
        if has_prior_pair:
            # Post-edit probe: only allow ancestor receipts when BOTH workbook and coord_map
            # hashes match the pre-edit recorded pair; any change requires current-run evidence.
            pair_matches = bool(
                _valid_sha(p_m) is not None
                and sha.lower() == p_m
                and bool(coord_map_norm)
                and _valid_sha(p_cm) is not None
                and live_cm_sha == p_cm
            )
            if pair_matches:
                if p_rid and p_rid in ({want_rid} | resume_ancestors):
                    unchanged_prior_pair = True
                    allowed_rids.add(p_rid)
                elif not p_rid and was_replayed and resume_ancestors:
                    unchanged_prior_pair = True
                    allowed_rids.update(resume_ancestors)
        elif was_replayed:
            allowed_rids.update(resume_ancestors)

        rp = workspace_root / _publish_receipt_rel_path(norm)
        coord_map_matched: bool | None = False if coord_map_norm else None
        actuals_prefill_applied: bool | None = None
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
                        pt_rec = rd.get("pending_transition") if isinstance(rd, dict) else None
                        if (
                            receipt_rid in allowed_rids
                            and path_ok
                            and cm_path_ok
                            and isinstance(pt_rec, dict)
                            and str(pt_rec.get("pre_model_sha256") or "").strip().lower() == r_sha
                            and str(pt_rec.get("post_model_sha256") or "").strip().lower() == sha.lower()
                            and str(pt_rec.get("pre_coord_map_sha256") or "").strip().lower() == r_cm_sha
                            and cm_sha == r_cm_sha
                            and _valid_sha(pt_rec.get("post_coord_map_sha256")) is not None
                        ):
                            pt_post_cm_rec = str(pt_rec.get("post_coord_map_sha256") or "").strip().lower()
                            scm_cand: Path | None = None
                            for k_scm in ("staged_coord_map_path", "staged_coord_map_abs_path"):
                                raw_scm = pt_rec.get(k_scm)
                                if isinstance(raw_scm, str) and raw_scm.strip():
                                    raw_p = Path(raw_scm.strip())
                                    raw_full = raw_p if raw_p.is_absolute() else (workspace_root / raw_p)
                                    if raw_full.is_symlink():
                                        scm_cand = None
                                        break
                                    res_p = raw_full.resolve()
                                    if res_p.is_file() and res_p.is_relative_to(workspace_root):
                                        scm_cand = res_p
                                        break
                            if scm_cand is not None:
                                try:
                                    scm_bytes = scm_cand.read_bytes()
                                    if hashlib.sha256(scm_bytes).hexdigest().lower() == pt_post_cm_rec:
                                        scm_doc = json.loads(scm_bytes.decode("utf-8"))
                                        if (
                                            isinstance(scm_doc, dict)
                                            and str(scm_doc.get("candidate_sha256") or "").strip().lower() == sha.lower()
                                            and str(scm_doc.get("run_id") or "").strip() in allowed_rids
                                        ):
                                            os.replace(scm_cand, cmp)
                                            cm_raw = cmp.read_bytes()
                                            cm_sha = hashlib.sha256(cm_raw).hexdigest().lower()
                                            live_cm_sha = cm_sha
                                            cm_doc = json.loads(cm_raw.decode("utf-8"))
                                except Exception:
                                    pass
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
                        if isinstance(cm_doc, dict):
                            actuals_prefill_applied = bool(cm_doc.get("actuals_prefill_applied"))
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
        actuals_prefill_applied = None

    ledger_matched: bool | None = None
    ledger_run_id: str | None = None
    ledger_final_status: str | None = None
    ledger_final_model_path: str | None = None
    ledger_final_model_sha256: str | None = None
    ledger_failed_stages: list[str] | None = None
    ledger_error: str | None = None
    if ledger_norm:
        ledger_matched = False
        try:
            lp = (workspace_root / ledger_norm).resolve()
            if not lp.is_file() or not lp.is_relative_to(workspace_root):
                ledger_error = "ledger_missing"
            else:
                ld = json.loads(lp.read_text(encoding="utf-8"))
                if not isinstance(ld, dict):
                    ledger_error = "ledger_invalid"
                else:
                    raw_lrid = ld.get("run_id")
                    ledger_run_id = raw_lrid.strip() if isinstance(raw_lrid, str) and raw_lrid.strip() else None
                    ledger_final_status = str(ld.get("final_status") or "").strip() or None
                    ledger_final_model_path = _norm_ws_rel(ld.get("final_model_path"))
                    ledger_final_model_sha256 = _valid_sha(ld.get("final_model_sha256"))
                    raw_lfs = ld.get("failed_stages")
                    ledger_failed_stages = (
                        [str(s).strip() for s in raw_lfs if isinstance(s, str) and s.strip()]
                        if isinstance(raw_lfs, list)
                        else None
                    )
                    exp_m = expected_model_sha256.strip().lower()
                    exp_st = expected_final_status.strip()
                    if not ok or not sha:
                        ledger_error = "candidate_unreadable"
                    elif exp_m and sha.lower() != exp_m:
                        ledger_error = "candidate_sha_changed"
                    elif ledger_final_status not in ("pass", "delivered_with_open_issues"):
                        ledger_error = "ledger_status_not_deliverable"
                    elif exp_st and ledger_final_status != exp_st:
                        ledger_error = "ledger_status_mismatch"
                    elif want_rid and ledger_run_id != want_rid:
                        ledger_error = "ledger_run_id_mismatch"
                    elif ledger_final_model_path != norm:
                        ledger_error = "ledger_candidate_path_mismatch"
                    elif not ledger_final_model_sha256 or ledger_final_model_sha256 != sha.lower():
                        ledger_error = "ledger_model_sha_mismatch"
                    else:
                        rem_ok = True
                        if ledger_final_status == "delivered_with_open_issues":
                            rem_rel = _norm_ws_rel(ld.get("remaining_issues_path")) or remaining_issues_norm
                            if not rem_rel:
                                rem_ok = False
                            else:
                                rp_rem = (workspace_root / rem_rel).resolve()
                                rem_ok = bool(
                                    rp_rem.is_file()
                                    and rp_rem.is_relative_to(workspace_root)
                                    and rp_rem.stat().st_size > 0
                                )
                        if not rem_ok:
                            ledger_error = "remaining_issues_missing"
                        else:
                            ledger_matched = True
        except Exception as exc:
            ledger_error = f"ledger_read_error:{type(exc).__name__}"

    return {
        "path": norm,
        "exists": ex,
        "readable": bool(ok),
        "model_sha256": sha,
        "coord_map_sha256": live_cm_sha,
        "run_matched": run_matched if want_rid else None,
        "receipt_run_id": receipt_rid,
        "coord_map_matched": coord_map_matched,
        "actuals_prefill_applied": actuals_prefill_applied if (coord_map_norm and coord_map_matched) else None,
        "unchanged_prior_pair": unchanged_prior_pair,
        "ledger_matched": ledger_matched,
        "ledger_run_id": ledger_run_id,
        "ledger_final_status": ledger_final_status,
        "ledger_final_model_path": ledger_final_model_path,
        "ledger_final_model_sha256": ledger_final_model_sha256,
        "ledger_failed_stages": ledger_failed_stages,
        "ledger_error": ledger_error,
    }


async def _run_modeling_helper_action(
    backend: Any,
    spec: dict[str, Any],
) -> dict[str, Any]:
    """Handle deterministic P1 host actions (cleanup_temp_files, check_hist_touched, update_p1)."""
    action = str(spec.get("action") or "").strip()
    workspace_dir = str(spec.get("workspace_dir") or ".")
    execute = getattr(backend, "aexecute", None)
    ws_root_raw = getattr(backend, "workspace_dir", None) or getattr(backend, "root_dir", None)
    raw_timeout = spec.get("timeout_seconds")
    step_timeout: float | None = (
        float(raw_timeout)
        if isinstance(raw_timeout, (int, float))
        and not isinstance(raw_timeout, bool)
        and raw_timeout > 0
        else None
    )

    async def _run_bounded(coro: Any) -> Any:
        if step_timeout is not None:
            async with asyncio.timeout(step_timeout):
                return await coro
        return await coro

    if action == "reconcile_actuals_pending":
        norm = _norm_rel_path(spec.get("candidate_path") or spec.get("path"), workspace_dir)
        cm_norm = _norm_rel_path(spec.get("coord_map_path"), workspace_dir)
        tk = str(spec.get("ticker") or "").strip().upper()
        if not norm or not tk:
            return {"ok": True, "updated": False, "cleared": [], "added": [], "remaining": [], "note": "missing_args"}
        if callable(execute):
            parts = [
                f"{_workspace_cd(backend)}python3 .agents/skills/dalton-model/scripts/model_actuals_autofill.py reconcile-pending",
                "--workspace-dir .",
                f"--ticker {shlex.quote(tk)}",
                f"--model {shlex.quote(norm)}",
            ]
            if cm_norm:
                parts.append(f"--coord-map {shlex.quote(cm_norm)}")
            try:
                resp = await _run_bounded(execute(" ".join(parts)))
                exit_code = int(getattr(resp, "exit_code", 1))
                output = str(getattr(resp, "output", "") or "").strip()
                if exit_code == 0 and output:
                    for line in reversed(output.splitlines()):
                        line = line.strip()
                        if line.startswith("{") and line.endswith("}"):
                            return json.loads(line)
                    return {"ok": False, "updated": False, "cleared": [], "added": [], "remaining": [], "error": f"输出无法解析：{output[:160]}"}
                return {"ok": False, "updated": False, "cleared": [], "added": [], "remaining": [], "error": f"命令退出码 {exit_code}: {output[:160]}"}
            except TimeoutError:
                return {"ok": False, "updated": False, "cleared": [], "added": [], "remaining": [], "error": f"待定格收尾同步超时（超过 {int(step_timeout or 0)} 秒）"}
            except Exception as exc:
                return {"ok": False, "updated": False, "cleared": [], "added": [], "remaining": [], "error": str(exc)}
        if ws_root_raw:
            import sys as _sys

            scripts_dir = str(
                Path(__file__).resolve().parents[3]
                / "plugins"
                / "dalton"
                / "skills"
                / "dalton-model"
                / "scripts"
            )
            if scripts_dir not in _sys.path:
                _sys.path.insert(0, scripts_dir)
            import model_actuals_autofill  # type: ignore[import-not-found]
            import model_fingerprint  # type: ignore[import-not-found]

            ws_p = Path(str(ws_root_raw)).expanduser().resolve()
            model_p = (ws_p / norm).resolve()
            if not model_p.is_file() or not model_p.is_relative_to(ws_p):
                return {"ok": True, "updated": False, "cleared": [], "added": [], "remaining": [], "note": "model_missing"}
            cm_doc_local: dict[str, Any] | None = None
            if cm_norm:
                cm_p = (ws_p / cm_norm).resolve()
                if cm_p.is_file() and cm_p.is_relative_to(ws_p):
                    try:
                        loaded = json.loads(cm_p.read_text(encoding="utf-8"))
                        if isinstance(loaded, dict):
                            cm_doc_local = loaded
                    except Exception:
                        cm_doc_local = None
            try:
                def _do_reconcile() -> dict[str, Any]:
                    fp_local = model_fingerprint.build_fingerprint(model_p, ticker=tk)
                    return model_actuals_autofill.reconcile_pending_cells(
                        workspace_dir=ws_p,
                        ticker=tk,
                        fingerprint=fp_local,
                        coord_map=cm_doc_local,
                    )

                return await _run_bounded(asyncio.to_thread(_do_reconcile))
            except TimeoutError:
                return {"ok": False, "updated": False, "cleared": [], "added": [], "remaining": [], "error": f"待定格收尾同步超时（超过 {int(step_timeout or 0)} 秒）"}
            except Exception as exc:
                return {"ok": False, "updated": False, "cleared": [], "added": [], "remaining": [], "error": str(exc)}
        return {"ok": True, "updated": False, "cleared": [], "added": [], "remaining": [], "note": "no_backend"}

    if action == "check_actuals_used":
        norm = _norm_rel_path(spec.get("candidate_path") or spec.get("path"), workspace_dir)
        plan_norm = _norm_rel_path(spec.get("plan_path"), workspace_dir)
        cm_norm = _norm_rel_path(spec.get("coord_map_path"), workspace_dir)
        if not norm or not plan_norm:
            return {"ok": False, "used": False, "reason": "缺少最终候选或预填计划路径"}
        if callable(execute):
            parts = [
                f"{_workspace_cd(backend)}python3 .agents/skills/dalton-model/scripts/model_actuals_autofill.py check-applied",
                "--workspace-dir .",
                f"--model {shlex.quote(norm)}",
                f"--plan {shlex.quote(plan_norm)}",
            ]
            if cm_norm:
                parts.append(f"--coord-map {shlex.quote(cm_norm)}")
            try:
                resp = await _run_bounded(execute(" ".join(parts)))
                exit_code = int(getattr(resp, "exit_code", 1))
                output = str(getattr(resp, "output", "") or "").strip()
                if exit_code == 0 and output:
                    for line in reversed(output.splitlines()):
                        line = line.strip()
                        if line.startswith("{") and line.endswith("}"):
                            return json.loads(line)
                    return {"ok": False, "used": False, "reason": f"预填判定输出无法解析：{output[:160]}"}
                return {"ok": False, "used": False, "reason": f"预填判定命令失败（退出码 {exit_code}）：{output[:160]}"}
            except TimeoutError:
                return {"ok": False, "used": False, "reason": f"预填判定超时（超过 {int(step_timeout or 0)} 秒）"}
            except Exception as exc:
                return {"ok": False, "used": False, "reason": f"预填判定异常：{exc}"}
        if ws_root_raw:
            import sys as _sys

            scripts_dir = str(
                Path(__file__).resolve().parents[3]
                / "plugins"
                / "dalton"
                / "skills"
                / "dalton-model"
                / "scripts"
            )
            if scripts_dir not in _sys.path:
                _sys.path.insert(0, scripts_dir)
            import model_actuals_autofill  # type: ignore[import-not-found]

            ws_p = Path(str(ws_root_raw)).expanduser().resolve()
            model_p = (ws_p / norm).resolve()
            plan_p = (ws_p / plan_norm).resolve()
            if not model_p.is_file() or not model_p.is_relative_to(ws_p):
                return {"ok": False, "used": False, "reason": "最终候选文件不存在"}
            if not plan_p.is_file() or not plan_p.is_relative_to(ws_p):
                return {"ok": False, "used": False, "reason": "预填计划文件不存在"}
            cm_doc_local = None
            if cm_norm:
                cm_p = (ws_p / cm_norm).resolve()
                if cm_p.is_file() and cm_p.is_relative_to(ws_p):
                    try:
                        loaded = json.loads(cm_p.read_text(encoding="utf-8"))
                        if isinstance(loaded, dict):
                            cm_doc_local = loaded
                    except Exception:
                        cm_doc_local = None
            try:
                return await _run_bounded(
                    asyncio.to_thread(
                        model_actuals_autofill.check_prefill_applied,
                        model_path=model_p,
                        plan_path=plan_p,
                        coord_map=cm_doc_local,
                    )
                )
            except TimeoutError:
                return {"ok": False, "used": False, "reason": f"预填判定超时（超过 {int(step_timeout or 0)} 秒）"}
            except Exception as exc:
                return {"ok": False, "used": False, "reason": f"预填判定异常：{exc}"}
        return {"ok": False, "used": False, "reason": "当前后端不支持最终模型预填判定"}

    if action == "verify_actuals":
        norm = _norm_rel_path(spec.get("candidate_path") or spec.get("path"), workspace_dir)
        rep_norm = _norm_rel_path(spec.get("report_path"), workspace_dir)
        tk = str(spec.get("ticker") or "").strip().upper()
        periods_raw = spec.get("periods")
        periods_list = [
            str(p).strip()
            for p in (periods_raw if isinstance(periods_raw, list) else [])
            if isinstance(p, str) and str(p).strip()
        ]
        if not norm or not tk:
            return {"ok": False, "status": "failed", "reason": "缺少最终候选路径或代码"}
        if callable(execute):
            parts = [
                f"{_workspace_cd(backend)}python3 .agents/skills/dalton-model/scripts/model_actuals_autofill.py verify",
                "--workspace-dir .",
                f"--ticker {shlex.quote(tk)}",
                f"--model {shlex.quote(norm)}",
            ]
            for per in periods_list:
                parts.append(f"--periods {shlex.quote(per)}")
            if rep_norm:
                parts.append(f"--report {shlex.quote(rep_norm)}")
            try:
                resp = await _run_bounded(execute(" ".join(parts)))
                exit_code = int(getattr(resp, "exit_code", 1))
                output = str(getattr(resp, "output", "") or "").strip()
                if exit_code == 0 and output:
                    for line in reversed(output.splitlines()):
                        line = line.strip()
                        if line.startswith("{") and line.endswith("}"):
                            data = json.loads(line)
                            if isinstance(data, dict):
                                if data.get("warning") and not data.get("checked"):
                                    return {"ok": False, "status": "failed", "reason": str(data["warning"])}
                                return {
                                    "ok": True,
                                    "status": "ok",
                                    "checked": int(data.get("checked") or 0),
                                    "matched": int(data.get("matched") or 0),
                                    "mismatched": int(data.get("mismatched") or 0),
                                    "uncalculated": int(data.get("uncalculated") or 0),
                                    "missing_disclosed": int(data.get("missing_disclosed") or 0),
                                    "report_path": data.get("report_path") or rep_norm,
                                    "reason": None,
                                }
                    return {"ok": False, "status": "failed", "reason": "核对命令无有效 JSON 输出"}
                err_cat = classify_workflow_error(None, output)
                prefix = "核对超时" if err_cat == "timeout" else f"核对命令退出码 {exit_code}"
                return {"ok": False, "status": "failed", "reason": f"{prefix}{('：' + output[:160]) if output else ''}"}
            except TimeoutError:
                return {"ok": False, "status": "failed", "reason": f"核对超时（超过 {int(step_timeout or 0)} 秒）"}
            except Exception as exc:
                err_txt = str(exc) or type(exc).__name__
                err_cat = classify_workflow_error(None, err_txt)
                prefix = "核对超时" if err_cat == "timeout" else "核对执行异常"
                return {"ok": False, "status": "failed", "reason": f"{prefix}：{err_txt}"}
        if ws_root_raw:
            import sys as _sys

            scripts_dir = str(
                Path(__file__).resolve().parents[3]
                / "plugins"
                / "dalton"
                / "skills"
                / "dalton-model"
                / "scripts"
            )
            if scripts_dir not in _sys.path:
                _sys.path.insert(0, scripts_dir)
            import model_actuals_autofill  # type: ignore[import-not-found]
            import model_fingerprint  # type: ignore[import-not-found]

            ws_p = Path(str(ws_root_raw)).expanduser().resolve()
            model_p = (ws_p / norm).resolve()
            if not model_p.is_file() or not model_p.is_relative_to(ws_p):
                return {"ok": False, "status": "failed", "reason": "最终候选文件不存在"}
            rep_p = (ws_p / rep_norm).resolve() if rep_norm else model_actuals_autofill.default_fill_report_path(ws_p, tk)
            try:
                def _do_verify() -> dict[str, Any]:
                    fp_local = model_fingerprint.build_fingerprint(model_p, ticker=tk)
                    res_v = model_actuals_autofill.run_verify(
                        workspace_dir=ws_p,
                        ticker=tk,
                        fingerprint=fp_local,
                        periods_args=periods_list or None,
                    )
                    model_actuals_autofill._upsert_verify_section_in_report(rep_p, res_v["ticker"], res_v["section_md"])
                    return res_v

                res_v = await _run_bounded(asyncio.to_thread(_do_verify))
                return {
                    "ok": True,
                    "status": "ok",
                    "checked": int(res_v.get("checked") or 0),
                    "matched": int(res_v.get("matched") or 0),
                    "mismatched": int(res_v.get("mismatched") or 0),
                    "uncalculated": int(res_v.get("uncalculated") or 0),
                    "missing_disclosed": int(res_v.get("missing_disclosed") or 0),
                    "report_path": rep_norm or model_actuals_autofill._rel_workspace_path(rep_p, ws_p),
                    "reason": None,
                }
            except TimeoutError:
                return {"ok": False, "status": "failed", "reason": f"核对超时（超过 {int(step_timeout or 0)} 秒）"}
            except Exception as exc:
                err_txt = str(exc) or type(exc).__name__
                err_cat = classify_workflow_error(None, err_txt)
                prefix = "核对超时" if err_cat == "timeout" else "核对执行异常"
                return {"ok": False, "status": "failed", "reason": f"{prefix}：{err_txt}"}
        return {"ok": False, "status": "failed", "reason": "当前后端不支持合计行核对"}

    if action == "cleanup_temp_files":
        norm = _norm_rel_path(spec.get("candidate_path") or spec.get("path"), workspace_dir)
        want_rid = str(spec.get("expected_run_id") or "").strip()
        if not norm:
            return {"ok": False, "status": "skipped", "reason": "candidate_path_missing", "cleaned": []}
        if not want_rid:
            return {"ok": False, "status": "skipped", "reason": "expected_run_id_missing", "cleaned": []}
        if callable(execute):
            parts = [
                f"{_workspace_cd(backend)}python3 .agents/skills/dalton-model/scripts/model_edit.py cleanup-temp-files",
                f"--model {shlex.quote(norm)}",
                "--workspace-dir .",
                f"--expected-run-id {shlex.quote(want_rid)}",
            ]
            try:
                resp = await execute(" ".join(parts))
                output = str(getattr(resp, "output", "") or "").strip()
                if int(getattr(resp, "exit_code", 1)) == 0 and output:
                    data = json.loads(output)
                    return {"ok": True, **data}
            except Exception as exc:
                return {"ok": False, "status": "error", "error": str(exc), "cleaned": []}
            return {"ok": False, "status": "error", "cleaned": []}
        if ws_root_raw:
            import sys as _sys

            scripts_dir = str(
                Path(__file__).resolve().parents[3]
                / "plugins"
                / "dalton"
                / "skills"
                / "dalton-model"
                / "scripts"
            )
            if scripts_dir not in _sys.path:
                _sys.path.insert(0, scripts_dir)
            import model_edit  # type: ignore[import-not-found]

            ws_p = Path(str(ws_root_raw)).expanduser().resolve()
            res = model_edit.cleanup_receipt_temp_files(
                ws_p / norm,
                workspace_dir=ws_p,
                expected_run_id=want_rid,
            )
            return {"ok": True, **res}
        return {"ok": False, "status": "skipped", "cleaned": []}

    if action == "check_hist_touched":
        norm = _norm_rel_path(spec.get("candidate_path") or spec.get("path"), workspace_dir)
        cm_norm = _norm_rel_path(spec.get("coord_map_path"), workspace_dir)
        prev_norm = _norm_rel_path(spec.get("prev_candidate_path"), workspace_dir)
        rdir_norm = _norm_rel_path(spec.get("research_dir"), workspace_dir)
        want_sha = _valid_sha(spec.get("expected_candidate_sha"))
        tk = str(spec.get("ticker") or "").strip().upper()
        if not norm:
            return {"ok": False, "touched_historical": True, "can_reuse_audit": False, "cells": []}
        if callable(execute):
            parts = [
                f"{_workspace_cd(backend)}python3 .agents/skills/dalton-model/scripts/model_check.py check-hist-touched",
                f"--candidate {shlex.quote(norm)}",
                "--workspace .",
                f"--ticker {shlex.quote(tk)}",
            ]
            if cm_norm:
                parts.append(f"--coord-map {shlex.quote(cm_norm)}")
            if prev_norm:
                parts.append(f"--prev-candidate {shlex.quote(prev_norm)}")
            if rdir_norm:
                parts.append(f"--research-dir {shlex.quote(rdir_norm)}")
            if want_sha:
                parts.append(f"--expected-candidate-sha {shlex.quote(want_sha)}")
            try:
                resp = await execute(" ".join(parts))
                output = str(getattr(resp, "output", "") or "").strip()
                if int(getattr(resp, "exit_code", 1)) == 0 and output:
                    data = json.loads(output)
                    return {**data, "ok": bool(data.get("ok", True))}
            except Exception as exc:
                return {"ok": False, "touched_historical": True, "can_reuse_audit": False, "cells": [], "error": str(exc)}
            return {"ok": False, "touched_historical": True, "can_reuse_audit": False, "cells": []}
        if ws_root_raw:
            model_check = _load_model_check_module()
            import model_fingerprint  # type: ignore[import-not-found]

            ws_p = Path(str(ws_root_raw)).expanduser().resolve()
            cand_p = ws_p / norm
            can_reuse = False
            prior_audit_sha = None
            pred_model_sha = None
            prev_cand_p: Path | None = (ws_p / prev_norm) if prev_norm else None
            pred: dict[str, Any] = {"valid": False, "reason": "research_dir_not_provided"}
            dump_p: Path | None = None
            if rdir_norm:
                dump_p = ws_p / rdir_norm / "model_dump"
                ldg = model_check._load_existing_ledger(dump_p / "model-verification.json")
                cur_idx = None
                if isinstance(ldg, dict) and isinstance(ldg.get("rounds"), list) and ldg["rounds"]:
                    cand_live = model_fingerprint.file_sha256(cand_p).lower() if cand_p.is_file() else ""
                    last_r = ldg["rounds"][-1]
                    if isinstance(last_r, dict) and str(last_r.get("model_sha256") or "").lower() == cand_live:
                        cur_idx = len(ldg["rounds"]) - 1
                pred = model_check._direct_predecessor_audit_info(ldg, current_round_index=cur_idx)
                if pred.get("valid") and prev_cand_p is None and pred.get("predecessor_candidate_path"):
                    prev_cand_p = model_check._resolve_ws_path(ws_p, pred.get("predecessor_candidate_path"))

            if prev_cand_p is not None:
                cmp_res = model_check._compare_adjacent_historical_cells(
                    prev_cand_p,
                    cand_p,
                    ticker=tk,
                    expected_prev_sha=pred.get("predecessor_model_sha256") if pred.get("valid") else None,
                    expected_cur_sha=want_sha,
                )
                hist_info = {
                    "ok": bool(cmp_res.get("ok")),
                    "touched_historical": bool(cmp_res.get("historical_changed")),
                    "cells": list(cmp_res.get("changed_cells") or []),
                    "unrecognized_columns": list(cmp_res.get("unrecognized_columns") or []),
                    "reason": cmp_res.get("reason"),
                }
            elif cm_norm:
                hist_info = model_check._inspect_coord_map_historical_edits(
                    cand_p,
                    ws_p / cm_norm,
                    ticker=tk,
                    expected_candidate_sha=want_sha,
                )
            else:
                hist_info = {
                    "ok": False,
                    "touched_historical": True,
                    "cells": ["<prev_candidate_missing>"],
                    "unrecognized_columns": [],
                    "reason": "prev_candidate_missing",
                }

            reuse_reason = hist_info.get("reason")
            if dump_p is not None:
                if pred.get("valid"):
                    prior_audit_sha = pred["evidence_model_sha256"]
                    pred_model_sha = pred["predecessor_model_sha256"]
                    disk_aud = model_check._validate_audit_report_on_disk(
                        dump_p, expected_sha=prior_audit_sha
                    )
                    if (
                        hist_info.get("ok")
                        and not hist_info.get("touched_historical")
                        and disk_aud.get("ok")
                        and disk_aud.get("counts") is not None
                    ):
                        can_reuse = True
                    elif not disk_aud.get("ok"):
                        reuse_reason = "; ".join(disk_aud.get("errors") or ["prior_audit_disk_invalid"])
                else:
                    reuse_reason = str(pred.get("reason") or "predecessor_invalid")
            return {
                **hist_info,
                "can_reuse_audit": can_reuse,
                "prior_audit_sha": prior_audit_sha,
                "predecessor_model_sha256": pred_model_sha,
                "reuse_reason": reuse_reason,
            }
        return {"ok": False, "touched_historical": True, "can_reuse_audit": False, "cells": []}

    if action == "read_audit_report":
        rdir_norm = _norm_rel_path(spec.get("research_dir"), workspace_dir)
        want_sha = _valid_sha(spec.get("expected_model_sha256"))
        if not rdir_norm:
            return {"ok": False, "errors": ["missing research_dir"]}
        dump_rel = f"{rdir_norm.rstrip('/')}/model_dump"
        aj_rel = f"{dump_rel}/model-audit.json"
        am_rel = f"{dump_rel}/model-audit.md"
        aj_txt = await _backend_read_text_opt(backend, aj_rel, ws_root_raw)
        am_txt = await _backend_read_text_opt(backend, am_rel, ws_root_raw)
        if not aj_txt or not am_txt:
            return {"ok": False, "errors": ["missing model-audit.json or model-audit.md"]}
        try:
            adoc = json.loads(aj_txt)
        except Exception as exc:
            return {"ok": False, "errors": [f"corrupt model-audit.json: {exc}"]}
        model_check = _load_model_check_module()
        v_res = model_check.validate_audit_report_payload(adoc, am_txt, expected_sha=want_sha)
        return {
            "ok": bool(v_res.get("ok")),
            "errors": list(v_res.get("errors") or []),
            "model_sha256": v_res.get("model_sha256"),
            "counts": v_res.get("counts"),
            "checked_count": int(v_res.get("checked_count") or 0),
            "possible_mismatch_items": list(v_res.get("possible_mismatch_items") or []),
            "missing_evidence_items": list(v_res.get("missing_evidence_items") or []),
        }

    if action == "verify_review_attachments":
        raw_paths = spec.get("paths") or []
        want_sha = _valid_sha(spec.get("expected_model_sha256"))
        valid_paths: list[str] = []
        stale_or_missing: list[dict[str, str]] = []
        for rp in raw_paths:
            norm_p = _norm_rel_path(rp, workspace_dir)
            if not norm_p:
                continue
            txt = await _backend_read_text_opt(backend, norm_p, ws_root_raw)
            if not txt or not txt.strip():
                stale_or_missing.append({"path": norm_p, "reason": "missing"})
                continue
            if want_sha:
                # Strictly parse the report's candidate SHA metadata field (never arbitrary substring!)
                matched_sha = report_matches_candidate_sha(norm_p, txt, want_sha)
                if not matched_sha:
                    stale_or_missing.append({"path": norm_p, "reason": "stale_model_sha256"})
                    continue
            valid_paths.append(norm_p)
        return {
            "ok": True,
            "valid_paths": valid_paths,
            "stale_or_missing": stale_or_missing,
        }

    if action == "update_p1":
        return await run_update_p1_ledger(backend, spec)

    return {"ok": False, "error": f"unknown action: {action}"}


def _extract_trailing_json_object(output: str) -> dict[str, Any] | None:
    """Extract the trailing JSON object from combined stdout/stderr text.

    Handles single-line and pretty-printed multi-line JSON preceded by harmless
    warnings (e.g. ``openpyxl`` ``UserWarning`` lines).
    """
    text = str(output or "").strip()
    if not text:
        return None
    try:
        whole = json.loads(text)
        if isinstance(whole, dict):
            return whole
    except ValueError:
        pass
    for line in reversed(text.splitlines()):
        s = line.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    return obj
            except ValueError:
                continue
    decoder = json.JSONDecoder()
    starts: list[int] = []
    if text.startswith("{"):
        starts.append(0)
    idx = text.find("\n{")
    while idx != -1:
        starts.append(idx + 1)
        idx = text.find("\n{", idx + 2)
    fallback_obj: dict[str, Any] | None = None
    for pos in reversed(starts):
        try:
            obj, end = decoder.raw_decode(text, pos)
        except ValueError:
            continue
        if isinstance(obj, dict):
            if not text[end:].strip():
                return obj
            if fallback_obj is None:
                fallback_obj = obj
    return fallback_obj


async def _backend_write_temp_json(
    backend: Any,
    rel_path: str,
    payload: Any,
    ws_root_raw: Any,
) -> bool:
    """Write a temporary JSON file via ``backend.awrite_text`` (or local workspace root)."""
    text = json.dumps(payload, ensure_ascii=False)
    awrite = getattr(backend, "awrite_text", None)
    if callable(awrite):
        try:
            res = await awrite(rel_path, text)
            if res is False:
                return False
            if isinstance(res, dict) and (res.get("error") or res.get("success") is False):
                return False
            if getattr(res, "error", None):
                return False
            if hasattr(res, "success") and getattr(res, "success") is False:
                return False
            return True
        except Exception:
            pass
    if ws_root_raw:
        try:
            p = Path(str(ws_root_raw)).expanduser().resolve() / rel_path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
            return True
        except OSError:
            pass
    return False


async def run_update_p1_ledger(backend: Any, spec: dict[str, Any]) -> dict[str, Any]:
    """Update the terminal P1 verification ledger via sandbox CLI or local module."""
    workspace_dir = str(spec.get("workspace_dir") or ".")
    execute = getattr(backend, "aexecute", None)
    ws_root_raw = getattr(backend, "workspace_dir", None) or getattr(backend, "root_dir", None)

    norm = _norm_rel_path(spec.get("candidate_path") or spec.get("path"), workspace_dir)
    rdir_norm = _norm_rel_path(spec.get("research_dir"), workspace_dir)
    tk = str(spec.get("ticker") or "").strip().upper()
    en_stages = spec.get("enabled_stages") or ["check", "consensus", "audit", "review"]
    audit_failed = bool(spec.get("audit_failed"))
    audit_reused_sha = _valid_sha(spec.get("audit_reused_sha"))
    review_result = spec.get("review_result") if isinstance(spec.get("review_result"), dict) else None
    review_failed = bool(spec.get("review_failed"))
    review_mode = str(spec.get("review_mode") or "").strip() or None
    review_note = str(spec.get("review_note") or "").strip() or None
    modeling_model = str(spec.get("modeling_model") or "").strip() or None
    reviewer_model = str(spec.get("reviewer_model") or "").strip() or None
    review_attached_files = (
        list(spec.get("review_attached_files"))
        if isinstance(spec.get("review_attached_files"), list)
        else None
    )
    want_rid = str(spec.get("expected_run_id") or "").strip() or None
    if not norm or not rdir_norm:
        return {"ok": False, "error": "missing candidate_path or research_dir"}
    if callable(execute):
        dump_dir_rel = f"{rdir_norm.rstrip('/')}/model_dump"
        parts = [
            f"{_workspace_cd(backend)}python3 .agents/skills/dalton-model/scripts/model_check.py update-p1",
            "--workspace .",
            f"--ticker {shlex.quote(tk)}",
            f"--research-dir {shlex.quote(rdir_norm)}",
            f"--candidate {shlex.quote(norm)}",
            f"--enabled-stages {shlex.quote(','.join(str(s) for s in en_stages))}",
        ]
        if audit_failed:
            parts.append("--audit-failed")
        if audit_reused_sha:
            parts.append(f"--audit-reused-sha {shlex.quote(audit_reused_sha)}")
        if review_failed:
            parts.append("--review-failed")
        elif review_result is not None:
            tmp_rev_rel = f"{dump_dir_rel}/.tmp_review_result.json"
            if await _backend_write_temp_json(backend, tmp_rev_rel, review_result, ws_root_raw):
                parts.append(f"--review-json {shlex.quote(tmp_rev_rel)}")
            else:
                parts.append(f"--review-json {shlex.quote(json.dumps(review_result, ensure_ascii=False))}")
        if review_mode:
            parts.append(f"--review-mode {shlex.quote(review_mode)}")
        if review_note:
            parts.append(f"--review-note {shlex.quote(review_note)}")
        if modeling_model:
            parts.append(f"--modeling-model {shlex.quote(modeling_model)}")
        if reviewer_model:
            parts.append(f"--reviewer-model {shlex.quote(reviewer_model)}")
        if review_attached_files:
            tmp_att_rel = f"{dump_dir_rel}/.tmp_review_attached.json"
            if await _backend_write_temp_json(backend, tmp_att_rel, review_attached_files, ws_root_raw):
                parts.append(f"--review-attached-files-json {shlex.quote(tmp_att_rel)}")
            else:
                parts.append(
                    f"--review-attached-files-json {shlex.quote(json.dumps(review_attached_files, ensure_ascii=False))}"
                )
        if want_rid:
            parts.append(f"--run-id {shlex.quote(want_rid)}")
        try:
            resp = await execute(" ".join(parts))
            output = str(getattr(resp, "output", "") or "").strip()
            if int(getattr(resp, "exit_code", 1)) == 0 and output:
                data = _extract_trailing_json_object(output)
                if data is not None:
                    return {"ok": True, **data}
                return {"ok": False, "error": f"unparseable update-p1 output: {output[:300]}"}
            return {"ok": False, "error": output[:300]}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
    if ws_root_raw:
        import sys as _sys

        scripts_dir = str(
            Path(__file__).resolve().parents[3]
            / "plugins"
            / "dalton"
            / "skills"
            / "dalton-model"
            / "scripts"
        )
        if scripts_dir not in _sys.path:
            _sys.path.insert(0, scripts_dir)
        import model_check  # type: ignore[import-not-found]

        ws_p = Path(str(ws_root_raw)).expanduser().resolve()
        res = model_check.update_p1_ledger(
            workspace_dir=ws_p,
            ticker=tk,
            research_dir=ws_p / rdir_norm,
            candidate_path=ws_p / norm,
            enabled_stages=[str(s) for s in en_stages],
            audit_failed=audit_failed,
            audit_reused_sha=audit_reused_sha,
            review_result=review_result,
            review_failed=review_failed,
            review_mode=review_mode,
            review_note=review_note,
            modeling_model=modeling_model,
            reviewer_model=reviewer_model,
            review_attached_files=review_attached_files,
            run_id=want_rid,
        )
        return {
            "ok": True,
            **{k: v for k, v in res.items() if k not in ("ledger", "audit_missing_evidence_items")},
        }
    return {"ok": False, "error": "backend supports neither aexecute nor local workspace root"}


async def _backend_read_text_opt(
    backend: Any,
    rel_path: str,
    ws_root_raw: Any,
) -> str | None:
    aread = getattr(backend, "aread_text", None)
    if callable(aread):
        try:
            txt = await aread(rel_path)
            if isinstance(txt, str):
                return txt
        except Exception:
            pass
    if ws_root_raw:
        p = Path(str(ws_root_raw)).expanduser().resolve() / rel_path
        if p.is_file():
            try:
                return p.read_text(encoding="utf-8")
            except OSError:
                pass
    return None


async def probe_model_candidate(
    backend: Any,
    spec: dict[str, Any],
    *,
    last_dispatch_error: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministically verify a candidate workbook on disk (zero LLM subagents).

    Checks file existence, workbook readability, SHA-256 digest, and (when
    ``require_receipt`` is true) matching publish receipt ``run_id`` + SHA-256
    (+ optional ``coord_map.json`` triple-binding and optional terminal
    ``model-verification.json`` ledger verification). Also serves deterministic
    P1 helper actions (``cleanup_temp_files``, ``check_hist_touched``, ``update_p1``,
    ``read_audit_report``, ``verify_review_attachments``).
    """
    if isinstance(spec, dict) and spec.get("action") in (
        "cleanup_temp_files",
        "check_hist_touched",
        "update_p1",
        "read_audit_report",
        "verify_review_attachments",
        "reconcile_actuals_pending",
        "check_actuals_used",
        "verify_actuals",
    ):
        return await _run_modeling_helper_action(backend, spec)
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
    prior_m_sha = _valid_sha(spec.get("prior_model_sha256")) or ""
    prior_cm_sha = _valid_sha(spec.get("prior_coord_map_sha256")) or ""
    prior_rid = str(spec.get("prior_receipt_run_id") or "").strip()
    ledger_norm = _norm_rel_path(spec.get("ledger_path"), workspace_dir) or ""
    expected_m_sha = _valid_sha(spec.get("expected_model_sha256")) or ""
    expected_final_status = str(spec.get("expected_final_status") or "").strip()
    rem_norm = _norm_rel_path(spec.get("remaining_issues_path"), workspace_dir) or ""

    base_out: dict[str, Any] = {
        "verified": False,
        "status": "unverified",
        "path": norm,
        "exists": False,
        "readable": False,
        "model_sha256": None,
        "coord_map_sha256": None,
        "run_matched": False,
        "receipt_run_id": None,
        "coord_map_matched": False if (require_receipt and coord_map_norm) else None,
        "unchanged_prior_pair": False,
        "ledger_matched": False if ledger_norm else None,
        "ledger_run_id": None,
        "ledger_final_status": None,
        "ledger_final_model_path": None,
        "ledger_final_model_sha256": None,
        "ledger_failed_stages": None,
        "ledger_error": None,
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

    extra_payload: dict[str, Any] = {}
    if prior_m_sha:
        extra_payload["prior_model_sha256"] = prior_m_sha
    if prior_cm_sha:
        extra_payload["prior_coord_map_sha256"] = prior_cm_sha
    if prior_rid:
        extra_payload["prior_receipt_run_id"] = prior_rid
    if ledger_norm:
        extra_payload["ledger_path"] = ledger_norm
    if expected_m_sha:
        extra_payload["expected_model_sha256"] = expected_m_sha
    if expected_final_status:
        extra_payload["expected_final_status"] = expected_final_status
    if rem_norm:
        extra_payload["remaining_issues_path"] = rem_norm
    extra_json = json.dumps(extra_payload) if extra_payload else ""

    parsed: dict[str, Any] | None = None
    probe_error: str | None = None

    execute = getattr(backend, "aexecute", None)
    if callable(execute):
        arg_tuple = [
            norm,
            want_rid,
            prog_norm,
            disp_lbl,
            run_dir_norm,
            resumed_from_norm,
            tr_rcpt_norm,
            coord_map_norm,
        ]
        if extra_json:
            arg_tuple.append(extra_json)
        cmd_args = " ".join(shlex.quote(a) for a in arg_tuple)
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
                    prior_model_sha256=prior_m_sha,
                    prior_coord_map_sha256=prior_cm_sha,
                    prior_receipt_run_id=prior_rid,
                    ledger_norm=ledger_norm,
                    expected_model_sha256=expected_m_sha,
                    expected_final_status=expected_final_status,
                    remaining_issues_norm=rem_norm,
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
    cm_sha_out = _valid_sha(parsed.get("coord_map_sha256"))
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
        "coord_map_sha256": cm_sha_out,
        "run_matched": run_matched,
        "receipt_run_id": receipt_rid,
        "coord_map_matched": parsed.get("coord_map_matched"),
        "actuals_prefill_applied": parsed.get("actuals_prefill_applied"),
        "unchanged_prior_pair": bool(parsed.get("unchanged_prior_pair")),
        "ledger_matched": parsed.get("ledger_matched"),
        "ledger_run_id": parsed.get("ledger_run_id"),
        "ledger_final_status": parsed.get("ledger_final_status"),
        "ledger_final_model_path": parsed.get("ledger_final_model_path"),
        "ledger_final_model_sha256": parsed.get("ledger_final_model_sha256"),
        "ledger_failed_stages": parsed.get("ledger_failed_stages"),
        "ledger_error": parsed.get("ledger_error"),
        "error": None,
        "error_category": None,
        "dispatch_error": last_dispatch_error,
    }
