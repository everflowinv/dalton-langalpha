// Shared Modeling v2 pipeline stages: runModelingPipeline, reviseModelForReport, writeFallbackLedger.
// Inlined into company-model, earnings-deep-update, and full-coverage by content assembly.

const _MODEL_SHA_RE = /^[0-9a-f]{64}$/i

const _MODEL_PREP_SCHEMA = {
  type: 'object',
  properties: {
    files: { type: 'array', items: { type: 'string', minLength: 1 } },
    summary: { type: 'string', minLength: 1 },
    mode: { type: 'string', enum: ['build', 'update'] },
    baseline_path: { type: ['string', 'null'] },
    baseline_sha256: { type: ['string', 'null'] },
    fingerprint_path: { type: ['string', 'null'] },
    consensus_path: { type: ['string', 'null'] },
    planned_output_path: { type: ['string', 'null'] },
    baseline_health_warning: { type: ['string', 'null'] },
    extract_single: { type: 'boolean' },
    filing_paths: { type: 'array', items: { type: 'string' } },
  },
  required: ['files', 'summary', 'mode'],
}

// Optional isolated actuals-autofill prep (Stage 1b): failure or timeout never fails required prep.
const _MODEL_ACTUALS_PREP_SCHEMA = {
  type: 'object',
  properties: {
    files: { type: 'array', items: { type: 'string', minLength: 1 } },
    summary: { type: 'string', minLength: 1 },
    actuals_plan_path: { type: ['string', 'null'] },
    actuals_report_path: { type: ['string', 'null'] },
    actuals_periods: { type: 'array', items: { type: 'string' } },
    actuals_period_end: { type: ['string', 'null'] },
    actuals_filled_cells: { type: ['integer', 'null'] },
    actuals_derived_cells: { type: ['integer', 'null'] },
    actuals_pending_rows: { type: ['integer', 'null'] },
    actuals_skipped_reason: { type: ['string', 'null'] },
  },
  required: ['summary'],
}

// Replayable planned output-path binding (written to an independent JSON artifact so resume
// keeps the exact same planned --out path and never increments the model version again).
const _MODEL_NEXT_PATH_SCHEMA = {
  type: 'object',
  properties: {
    files: { type: 'array', items: { type: 'string', minLength: 1 } },
    summary: { type: 'string', minLength: 1 },
    next_path: { type: ['string', 'null'] },
  },
  required: ['files', 'summary', 'next_path'],
}

// Non-replayable live disk probe for a pre-bound candidate path (carries `path`, no `files`/`file`).
const _MODEL_DISK_PROBE_SCHEMA = {
  type: 'object',
  properties: {
    path: { type: ['string', 'null'] },
    exists: { type: 'boolean' },
    readable: { type: 'boolean' },
    model_sha256: { type: ['string', 'null'] },
    coord_map_sha256: { type: ['string', 'null'] },
    run_matched: { type: ['boolean', 'null'] },
    receipt_run_id: { type: ['string', 'null'] },
  },
  required: ['path', 'exists', 'readable'],
}

// Non-replayable live disk probe for full-coverage required worksheets (carries `candidate_path`, no `files`/`file`).
// Matches `model_check.py check-sheets` stdout JSON 1:1 so a child can return the script output verbatim.
const _MODEL_SHEET_GATE_SCHEMA = {
  type: 'object',
  properties: {
    candidate_path: { type: ['string', 'null'] },
    status: { type: 'string', enum: ['complete', 'missing', 'unverified'] },
    readable: { type: 'boolean' },
    workflow: { type: ['string', 'null'] },
    mode: { type: ['string', 'null'] },
    sheet_names: { type: 'array', items: { type: 'string' } },
    missing_required_sheets: { type: 'array', items: { type: 'string' } },
    summary: { type: 'string', minLength: 1 },
  },
  required: ['candidate_path', 'status', 'sheet_names', 'missing_required_sheets', 'summary'],
}

// Non-replayable live state query (no files/file field; journal.py never replays {run_id}-only queries).
const _MODEL_RUN_ID_SCHEMA = {
  type: 'object',
  properties: {
    run_id: { type: ['string', 'null'] },
  },
  required: ['run_id'],
}

const _MODEL_STAGE2A_SCHEMA = {
  type: 'object',
  properties: {
    files: { type: 'array', items: { type: 'string', minLength: 1 } },
    summary: { type: 'string', minLength: 1 },
    candidate_path: { type: ['string', 'null'] },
    model_sha256: { type: ['string', 'null'] },
    recalc_status: { type: ['string', 'null'] },
    actuals_applied: { type: ['boolean', 'null'] },
    actuals_skipped_reason: { type: ['string', 'null'] },
  },
  required: ['files', 'summary', 'candidate_path'],
}

const _MODEL_STAGE2B_SCHEMA = {
  type: 'object',
  properties: {
    files: { type: 'array', items: { type: 'string', minLength: 1 } },
    summary: { type: 'string', minLength: 1 },
    candidate_path: { type: ['string', 'null'] },
    model_sha256: { type: ['string', 'null'] },
    recalc_status: { type: ['string', 'null'] },
    consensus_status: { type: ['string', 'null'] },
    consensus_diff_generated: { type: 'boolean' },
  },
  required: ['files', 'summary', 'consensus_diff_generated'],
}

const _MODEL_CHECK_SCHEMA = {
  type: 'object',
  properties: {
    files: { type: 'array', items: { type: 'string', minLength: 1 } },
    summary: { type: 'string', minLength: 1 },
    readable: { type: 'boolean' },
    final_status: { type: 'string', enum: ['pass', 'delivered_with_open_issues', 'failed_unusable'] },
    model_sha256: { type: ['string', 'null'] },
    actionable_count: { type: 'integer' },
    actionable_issues: { type: 'array', items: { type: 'string' } },
    baseline_legacy_issues: { type: 'array', items: { type: 'string' } },
    missing_evidence_issues: { type: 'array', items: { type: 'string' } },
    not_applicable_issues: { type: 'array', items: { type: 'string' } },
    missing_required_sheets: { type: 'array', items: { type: 'string' } },
    remaining_issues_path: { type: ['string', 'null'] },
    summary_10lines: { type: ['string', 'null'] },
    run_id: { type: ['string', 'null'] },
  },
  required: ['files', 'summary', 'readable', 'final_status', 'actionable_count', 'missing_required_sheets'],
}

// Stage 4 (P1): server-side historical number audit (`check_model_numbers`, hint-only)
const _MODEL_AUDIT_SCHEMA = {
  type: 'object',
  properties: {
    files: { type: 'array', items: { type: 'string', minLength: 1 } },
    summary: { type: 'string', minLength: 1 },
    audit_json_path: { type: ['string', 'null'] },
    audit_md_path: { type: ['string', 'null'] },
    model_sha256: { type: ['string', 'null'] },
    match_count: { type: 'integer' },
    possible_mismatch_count: { type: 'integer' },
    missing_evidence_count: { type: 'integer' },
    possible_mismatch_items: { type: 'array', items: { type: 'string' } },
    missing_evidence_items: { type: 'array', items: { type: 'string' } },
  },
  required: ['files', 'summary', 'model_sha256', 'match_count', 'possible_mismatch_count', 'missing_evidence_count'],
}

// Stage 5 (P1): zero-tool cross-family independent model review (`dalton-model-reviewer`)
const _MODEL_REVIEW_VERDICT_SCHEMA = {
  type: 'object',
  properties: {
    verdict: { type: 'string', enum: ['pass', 'revise'] },
    summary: { type: 'string', minLength: 1 },
    must_fix: { type: 'array', items: { type: 'string' } },
    notes: { type: 'array', items: { type: 'string' } },
  },
  required: ['verdict', 'summary', 'must_fix', 'notes'],
}

const _MODEL_FIX_SCHEMA = {
  type: 'object',
  properties: {
    files: { type: 'array', items: { type: 'string', minLength: 1 } },
    summary: { type: 'string', minLength: 1 },
    candidate_path: { type: ['string', 'null'] },
    model_sha256: { type: ['string', 'null'] },
    recalc_status: { type: ['string', 'null'] },
    consensus_diff_generated: { type: 'boolean' },
  },
  required: ['files', 'summary', 'candidate_path'],
}

const _MODEL_LEDGER_SCHEMA = {
  type: 'object',
  properties: {
    files: { type: 'array', items: { type: 'string', minLength: 1 } },
    summary: { type: 'string', minLength: 1 },
    final_status: { type: 'string', enum: ['delivered_with_open_issues', 'failed_unusable'] },
    model_sha256: { type: ['string', 'null'] },
    run_id: { type: ['string', 'null'] },
    failed_stages: { type: 'array', items: { type: 'string' } },
  },
  required: ['files', 'summary', 'final_status'],
}

const _MODEL_NOTE_SCHEMA = {
  type: 'object',
  properties: {
    files: { type: 'array', items: { type: 'string', minLength: 1 } },
    summary: { type: 'string', minLength: 1 },
  },
  required: ['files', 'summary'],
}

const _MODEL_REV_EDIT_SCHEMA = {
  type: 'object',
  properties: {
    files: { type: 'array', items: { type: 'string', minLength: 1 } },
    summary: { type: 'string', minLength: 1 },
    changed: { type: 'boolean' },
    model_path: { type: ['string', 'null'] },
    model_sha256: { type: ['string', 'null'] },
    recalc_status: { type: ['string', 'null'] },
  },
  required: ['files', 'summary', 'changed', 'model_path'],
}

const _MODEL_REV_DIFF_SCHEMA = {
  type: 'object',
  properties: {
    files: { type: 'array', items: { type: 'string', minLength: 1 } },
    summary: { type: 'string', minLength: 1 },
    consensus_diff_generated: { type: 'boolean' },
  },
  required: ['files', 'summary', 'consensus_diff_generated'],
}

const _MODEL_REV_REPORT_SYNC_SCHEMA = {
  type: 'object',
  properties: {
    files: { type: 'array', items: { type: 'string', minLength: 1 } },
    summary: { type: 'string', minLength: 1 },
    report_sha256: { type: ['string', 'null'] },
  },
  required: ['files', 'summary'],
}

// Non-replayable live disk probe for consensus-diff.{json,md} bound to a specific model_sha256.
const _MODEL_CONSENSUS_PROBE_SCHEMA = {
  type: 'object',
  properties: {
    path: { type: ['string', 'null'] },
    json_ok: { type: 'boolean' },
    md_ok: { type: 'boolean' },
    matched: { type: 'boolean' },
  },
  required: ['path', 'json_ok', 'md_ok', 'matched'],
}

// Non-replayable live disk probe for report sync & real report SHA-256 measurement.
const _MODEL_REPORT_SYNC_PROBE_SCHEMA = {
  type: 'object',
  properties: {
    path: { type: ['string', 'null'] },
    exists: { type: 'boolean' },
    synced: { type: 'boolean' },
    report_sha256: { type: ['string', 'null'] },
  },
  required: ['path', 'exists', 'synced'],
}

function _mNormalizePosixPath(rawPath) {
  if (typeof rawPath !== 'string') return null
  const trimmed = rawPath.trim().replace(/\\/g, '/')
  if (!trimmed) return null
  const isAbs = trimmed.startsWith('/')
  const segs = trimmed.split('/')
  const stack = []
  for (const seg of segs) {
    if (!seg || seg === '.') continue
    if (seg === '..') {
      if (stack.length > 0) {
        stack.pop()
      } else if (!isAbs) {
        return null
      }
      continue
    }
    stack.push(seg)
  }
  if (isAbs) return '/' + stack.join('/')
  return stack.length ? stack.join('/') : null
}

function _mResolveWorkspaceRoot(workspaceDir, workspaceRoot = null) {
  const a = typeof args === 'object' && args !== null ? args : null
  const candidates = [
    workspaceRoot,
    a && typeof a.__workspace_root === 'string' ? a.__workspace_root : null,
    typeof workspaceDir === 'string' && workspaceDir.trim().replace(/\\/g, '/').startsWith('/')
      ? workspaceDir
      : null,
  ]
  for (const cand of candidates) {
    if (typeof cand !== 'string' || !cand.trim()) continue
    const norm = _mNormalizePosixPath(cand)
    if (norm && norm.startsWith('/')) {
      return norm.length > 1 ? norm.replace(/\/+$/, '') : '/'
    }
  }
  return null
}

function _mValidModelOutPath(p, baselinePath, workspaceDir, workspaceRoot = null) {
  const raw = _mNormPath(p, workspaceDir, workspaceRoot)
  if (!raw) return null
  const norm = raw.replace(/\\/g, '/')
  if (norm.startsWith('/')) return null
  const parts = norm.split('/')
  if (parts.some((seg) => !seg || seg === '.' || seg === '..')) return null
  if (parts[0] !== 'model' || parts.length < 2) return null
  if (!/\.xlsx$/i.test(norm)) return null
  const normBase = _mNormPath(baselinePath, workspaceDir, workspaceRoot)
  if (normBase && norm === normBase.replace(/\\/g, '/')) return null
  return norm
}

function _mNormPath(p, workspaceDir, workspaceRoot = null) {
  if (typeof p !== 'string') return null
  const raw = p.trim().replace(/\\/g, '/')
  if (!raw) return null
  const root = _mResolveWorkspaceRoot(workspaceDir, workspaceRoot)
  if (raw.startsWith('/')) {
    const normAbs = _mNormalizePosixPath(raw)
    if (!normAbs) return null
    if (root) {
      if (normAbs === root) return null
      const prefix = root === '/' ? '/' : root + '/'
      if (normAbs.startsWith(prefix)) {
        return normAbs.slice(prefix.length) || null
      }
    }
    return normAbs
  }
  let s = raw.replace(/^\.\//, '')
  const w = typeof workspaceDir === 'string'
    ? workspaceDir.trim().replace(/\\/g, '/').replace(/\/+$/, '').replace(/^\.\//, '')
    : ''
  if (w && w !== '.' && !w.startsWith('/') && s.startsWith(w + '/')) {
    s = s.slice(w.length + 1)
  }
  return _mNormalizePosixPath(s)
}

function _mValidSha(v) {
  return typeof v === 'string' && _MODEL_SHA_RE.test(v.trim()) ? v.trim().toLowerCase() : null
}

function _mPushUnique(arr, item) {
  if (item && !arr.includes(item)) arr.push(item)
}

function _mRemoveItem(arr, item) {
  const idx = arr.indexOf(item)
  if (idx !== -1) arr.splice(idx, 1)
}

function _mServerModelReviewerMeta(ctx) {
  if (ctx && typeof ctx.modelReviewerMeta === 'object' && ctx.modelReviewerMeta !== null) {
    return ctx.modelReviewerMeta
  }
  const a = typeof args === 'object' && args !== null ? args : null
  if (a && typeof a.__model_reviewer_meta === 'object' && a.__model_reviewer_meta !== null) {
    return a.__model_reviewer_meta
  }
  return null
}

function _mEnabledStages(ctx) {
  const base = ['check', 'consensus']
  let raw = null
  if (ctx && Array.isArray(ctx.enabledStages)) {
    raw = ctx.enabledStages
  } else {
    const a = typeof args === 'object' && args !== null ? args : null
    if (a && Array.isArray(a.__modeling_enabled_stages)) {
      raw = a.__modeling_enabled_stages
    }
  }
  if (!Array.isArray(raw)) return base
  const out = base.slice()
  for (const st of raw) {
    const s = String(st || '').trim()
    if ((s === 'audit' || s === 'review') && !out.includes(s)) out.push(s)
  }
  return out
}

function _mCollectFilingPaths(ctx, prep, W) {
  const raw = []
  if (ctx && Array.isArray(ctx.filingPaths)) raw.push(...ctx.filingPaths)
  const a = typeof args === 'object' && args !== null ? args : null
  if (a && Array.isArray(a.filing_paths)) raw.push(...a.filing_paths)
  if (prep && Array.isArray(prep.filing_paths)) raw.push(...prep.filing_paths)
  if (prep && Array.isArray(prep.files)) {
    for (const f of prep.files) {
      const n = _mNormPath(f, W)
      if (!n) continue
      const low = n.toLowerCase()
      if (low.includes('model_dump/') || low.includes('fingerprint') || low.includes('consensus') || low.endsWith('/mapping.md') || low === 'mapping.md') {
        continue
      }
      if (
        (low.startsWith('work/uploads/') || low.startsWith('data/filings/') || low.startsWith('filings/') || low.startsWith('data/sec/')) &&
        /\.(pdf|html|htm|json|md|txt)$/i.test(low)
      ) {
        raw.push(n)
      }
    }
  }
  const out = []
  for (const item of raw) {
    const n = _mNormPath(item, W)
    if (n && !out.includes(n)) out.push(n)
  }
  return out
}

async function _mCleanupReceiptTempFiles(candidatePath, W, runId) {
  if (!candidatePath || typeof probeModelCandidate !== 'function') return []
  try {
    const res = await probeModelCandidate({
      action: 'cleanup_temp_files',
      candidate_path: candidatePath,
      workspace_dir: W || '.',
      expected_run_id: runId || null,
    })
    return res && Array.isArray(res.cleaned) ? res.cleaned : []
  } catch (e) {
    log(`[modeling] 清理发布回执临时文件跳过：${String(e && e.message ? e.message : e)}`)
    return []
  }
}

const _ACTUALS_FINALIZE_RESERVE_S = 90
const _ACTUALS_FINALIZE_STEP_CAP_S = 30

function _mActualsStepTimeout(runDeadlineAt) {
  if (typeof runDeadlineAt !== 'number' || !Number.isFinite(runDeadlineAt) || runDeadlineAt <= 0) {
    return _ACTUALS_FINALIZE_STEP_CAP_S
  }
  const rem = runDeadlineAt - Date.now() / 1000
  if (rem <= _ACTUALS_FINALIZE_RESERVE_S) {
    return 0
  }
  const avail = Math.floor(rem - _ACTUALS_FINALIZE_RESERVE_S)
  if (avail < 1) {
    return 0
  }
  return Math.min(_ACTUALS_FINALIZE_STEP_CAP_S, avail)
}

async function _mReconcileActualsPending(candidatePath, coordMapPath, ticker, W, timeoutSeconds = null) {
  if (!candidatePath || !ticker || typeof probeModelCandidate !== 'function') {
    return { ok: true, skipped: true }
  }
  try {
    const res = await probeModelCandidate({
      action: 'reconcile_actuals_pending',
      candidate_path: candidatePath,
      coord_map_path: coordMapPath || null,
      ticker,
      workspace_dir: W || '.',
      timeout_seconds: timeoutSeconds || null,
    })
    if (!res || typeof res !== 'object') {
      return { ok: false, error: '待定格收尾同步无返回结果' }
    }
    if (res.ok === false) {
      return { ok: false, error: String(res.error || '待定格收尾同步失败') }
    }
    return res
  } catch (e) {
    const msg = String(e && e.message ? e.message : e)
    log(`[modeling] 更新映射 pending_cells 跳过：${msg}`)
    return { ok: false, error: msg }
  }
}

async function _mCheckActualsUsedOnFinalModel(candidatePath, planPath, coordMapPath, W, timeoutSeconds = null) {
  if (!candidatePath || !planPath) {
    return { ok: false, used: false, reason: '缺少最终候选或预填计划路径' }
  }
  if (typeof probeModelCandidate !== 'function') {
    return { ok: false, used: false, reason: '当前运行环境不支持最终模型预填核对' }
  }
  try {
    const res = await probeModelCandidate({
      action: 'check_actuals_used',
      candidate_path: candidatePath,
      plan_path: planPath,
      coord_map_path: coordMapPath || null,
      workspace_dir: W || '.',
      timeout_seconds: timeoutSeconds || null,
    })
    if (!res || typeof res !== 'object') {
      return { ok: false, used: false, reason: '最终模型预填核对无返回结果' }
    }
    return {
      ok: Boolean(res.ok),
      used: Boolean(res.ok && res.used === true),
      matched_cells: typeof res.matched_cells === 'number' ? res.matched_cells : 0,
      total_planned_cells: typeof res.total_planned_cells === 'number' ? res.total_planned_cells : 0,
      reason: typeof res.reason === 'string' && res.reason.trim() ? res.reason.trim() : null,
    }
  } catch (e) {
    const msg = String(e && e.message ? e.message : e)
    log(`[modeling] 最终模型预填核对异常：${msg}`)
    return { ok: false, used: false, reason: `最终模型预填核对失败：${msg}` }
  }
}

async function _mVerifyActualsOnDelivery(candidatePath, periods, reportPath, ticker, W, timeoutSeconds = null) {
  if (!candidatePath || !ticker) {
    return { ok: false, status: 'failed', reason: '缺少最终候选路径或代码' }
  }
  if (typeof probeModelCandidate !== 'function') {
    return { ok: false, status: 'failed', reason: '当前运行环境不支持合计行核对' }
  }
  try {
    const res = await probeModelCandidate({
      action: 'verify_actuals',
      candidate_path: candidatePath,
      periods: Array.isArray(periods) ? periods : [],
      report_path: reportPath || null,
      ticker,
      workspace_dir: W || '.',
      timeout_seconds: timeoutSeconds || null,
    })
    if (!res || typeof res !== 'object') {
      return { ok: false, status: 'failed', reason: '合计行核对无输出' }
    }
    if (!res.ok || res.status !== 'ok') {
      return {
        ok: false,
        status: 'failed',
        reason: typeof res.reason === 'string' && res.reason.trim() ? res.reason.trim() : '合计行核对失败',
      }
    }
    return res
  } catch (e) {
    const msg = String(e && e.message ? e.message : e)
    const cat = _mClassifyError('error', msg)
    const prefix = cat === 'timeout' ? '合计行核对超时' : '合计行核对异常'
    log(`[modeling] ${prefix}（仅作提示，不影响建模结论）：${msg}`)
    return { ok: false, status: 'failed', reason: `${prefix}：${msg}` }
  }
}

async function _mCheckHistTouched(candidatePath, coordMapPath, ticker, W, opts = {}) {
  if (!candidatePath) {
    return { ok: false, touched_historical: true, can_reuse_audit: false, cells: [] }
  }
  if (typeof probeModelCandidate === 'function') {
    try {
      const res = await probeModelCandidate({
        action: 'check_hist_touched',
        candidate_path: candidatePath,
        prev_candidate_path: opts.prevCandidatePath || null,
        coord_map_path: coordMapPath || null,
        ticker,
        workspace_dir: W || '.',
        research_dir: opts.researchDir || null,
        expected_candidate_sha: opts.expectedCandidateSha || null,
      })
      if (res && typeof res.touched_historical === 'boolean') {
        return res
      }
    } catch (e) {
      log(`[modeling] 历史格改动核查失败，按需补跑数字核验：${String(e && e.message ? e.message : e)}`)
    }
  }
  return { ok: false, touched_historical: true, can_reuse_audit: false, cells: [] }
}

async function _mReadAuditReportOnDisk(researchDir, expectedSha, W) {
  if (typeof probeModelCandidate !== 'function') {
    return { available: false }
  }
  try {
    const res = await probeModelCandidate({
      action: 'read_audit_report',
      research_dir: researchDir,
      expected_model_sha256: expectedSha || null,
      workspace_dir: W || '.',
    })
    return { available: true, ...(res || { ok: false, errors: ['empty probe response'] }) }
  } catch (e) {
    return { available: true, ok: false, errors: [String(e && e.message ? e.message : e)] }
  }
}

async function _mVerifyReviewAttachments(paths, expectedSha, W) {
  const normList = paths.map((p) => _mNormPath(p, W) || p).filter(Boolean)
  if (typeof probeModelCandidate !== 'function') {
    // Host driver still enforces single-read candidate-SHA binding when reviewDraft is set;
    // when probe helper is absent in unit tests, pass normalized paths to driver for verification.
    return { available: false, valid_paths: normList, stale_or_missing: [] }
  }
  try {
    const res = await probeModelCandidate({
      action: 'verify_review_attachments',
      paths: normList,
      expected_model_sha256: expectedSha || null,
      workspace_dir: W || '.',
    })
    if (res && res.ok && Array.isArray(res.valid_paths)) {
      return {
        available: true,
        valid_paths: res.valid_paths,
        stale_or_missing: Array.isArray(res.stale_or_missing) ? res.stale_or_missing : [],
      }
    }
  } catch (e) {
    log(`[modeling] 审查附件哈希校验异常，按本轮缺证据排除未验附件：${String(e && e.message ? e.message : e)}`)
  }
  // Fail-closed: never silently pass unverified paths through on probe failure
  return {
    available: true,
    valid_paths: [],
    stale_or_missing: normList.map((p) => ({ path: p, reason: 'probe_failed' })),
  }
}

async function _mUpdateP1Ledger(opts) {
  if (typeof probeModelCandidate !== 'function') {
    return { ok: false, skipped: true }
  }
  try {
    const res = await probeModelCandidate({
      action: 'update_p1',
      workspace_dir: opts.workspaceDir || '.',
      ticker: opts.ticker,
      research_dir: opts.researchDir,
      candidate_path: opts.candidatePath,
      enabled_stages: opts.enabledStages || ['check', 'consensus'],
      audit_failed: Boolean(opts.auditFailed),
      audit_reused_sha: opts.auditReusedSha || null,
      review_result: opts.reviewResult || null,
      review_failed: Boolean(opts.reviewFailed),
      review_mode: opts.reviewMode || null,
      review_note: opts.reviewNote || null,
      modeling_model: opts.modelingModel || null,
      reviewer_model: opts.reviewerModel || null,
      expected_run_id: opts.runId || null,
    })
    return res || { ok: false }
  } catch (e) {
    log(`[modeling] 更新 P1 账本失败：${String(e && e.message ? e.message : e)}`)
    return { ok: false, error: String(e && e.message ? e.message : e) }
  }
}

function _mSameBoundPath(reported, boundRel, workspaceDir, workspaceRoot = null) {
  if (typeof reported !== 'string' || typeof boundRel !== 'string') return false
  const root = _mResolveWorkspaceRoot(workspaceDir, workspaceRoot)
  const want = _mNormPath(boundRel, workspaceDir, root)
  if (!want || want.startsWith('/')) return false
  const repRaw = reported.trim().replace(/\\/g, '/')
  if (!repRaw) return false
  if (repRaw.startsWith('/')) {
    if (!root) return false
    const normRep = _mNormalizePosixPath(repRaw)
    if (!normRep || !normRep.startsWith('/')) return false
    const expectedAbs = (root === '/' ? '' : root) + '/' + want
    return normRep === expectedAbs
  }
  const rep = _mNormPath(repRaw, workspaceDir, root)
  return Boolean(rep && !rep.startsWith('/') && rep === want)
}

function _mHasPath(files, target, workspaceDir, workspaceRoot = null) {
  const want = _mNormPath(target, workspaceDir, workspaceRoot)
  if (!want || !Array.isArray(files)) return false
  return files.some((f) => {
    const raw = typeof f === 'string' ? f.split('|', 1)[0] : null
    return _mSameBoundPath(raw, want, workspaceDir, workspaceRoot)
  })
}

const _mLastErrorByLabel = {}
const _MODEL_HTTP_402_RE = /(?:(?:http|status(?:_code)?|error(?:[\s_]+code)?|code)\s*[:=#]?\s*402\b|\b402\s+payment\s+required\b)/i

function _mClassifyError(status, errText) {
  const st = String(status || '').trim().toLowerCase()
  const err = String(errText || '').trim().toLowerCase()
  if (
    _MODEL_HTTP_402_RE.test(err) ||
    err.includes('balance exhausted') ||
    err.includes('usage balance exhausted') ||
    err.includes('out_of_credit') ||
    err.includes('insufficient_quota') ||
    err.includes('quota_exceeded') ||
    err.includes('quota exhausted') ||
    err.includes('quota reached') ||
    err.includes('plan_limit') ||
    err.includes('credit balance') ||
    err.includes('账户余额已用完') ||
    err.includes('订阅额度已用完') ||
    err.includes('配额已用完') ||
    err.includes('额度耗尽') ||
    err.includes('余额已用完')
  ) {
    return 'quota_exhausted'
  }
  if (st === 'timeout' || err.includes('timed out') || err.includes('timeout') || err.includes('time limit') || err.includes('超时')) {
    return 'timeout'
  }
  return 'other'
}

function _mGetLastError(label) {
  const key = String(label || '')
  if (key && _mLastErrorByLabel[key]) {
    return _mLastErrorByLabel[key]
  }
  if (key && typeof lastDispatchError === 'function') {
    try {
      const hostErr = lastDispatchError(key)
      if (hostErr && typeof hostErr === 'object') {
        const cat = hostErr.category || _mClassifyError(hostErr.status, hostErr.error)
        return { status: hostErr.status || 'error', error: hostErr.error || '', category: cat }
      }
    } catch (_e) {
      // ignore host lookup error
    }
  }
  return null
}

function _mErrorCategoryLabel(category) {
  if (category === 'quota_exhausted') return '模型额度耗尽'
  if (category === 'timeout') return '超时'
  return '执行失败'
}

function _mClipErrorDetail(errText) {
  const s = String(errText || '').replace(/\s+/g, ' ').trim()
  if (!s) return ''
  return s.length > 160 ? `${s.slice(0, 160)}...` : s
}

async function _mSafeAgent(prompt, opts) {
  const lbl = opts && opts.label ? String(opts.label) : ''
  if (lbl) delete _mLastErrorByLabel[lbl]
  try {
    return await agent(prompt, opts)
  } catch (err) {
    if (err instanceof TypeError || err instanceof ReferenceError) throw err
    const errText = String(err)
    if (lbl) {
      _mLastErrorByLabel[lbl] = {
        status: 'error',
        error: errText,
        category: _mClassifyError('error', errText),
      }
    }
    log(`[modeling] 子任务异常（${lbl || 'unknown'}）：${errText}`)
    return null
  }
}

function _mServerBoundRunContext(ctx) {
  const a = typeof args === 'object' && args !== null ? args : null
  const runId =
    (ctx && typeof ctx.boundRunId === 'string' && ctx.boundRunId.trim()) ||
    (a && typeof a.__run_id === 'string' && a.__run_id.trim()) ||
    null
  const runDir =
    (ctx && typeof ctx.boundRunDir === 'string' && ctx.boundRunDir.trim()) ||
    (a && typeof a.__run_dir === 'string' && a.__run_dir.trim()) ||
    null
  const resumedFrom =
    (ctx && typeof ctx.boundResumedFrom === 'string' && ctx.boundResumedFrom.trim()) ||
    (a && typeof a.__resumed_from === 'string' && a.__resumed_from.trim()) ||
    null
  const workspaceRoot = _mResolveWorkspaceRoot(
    ctx && typeof ctx.workspaceDir === 'string' ? ctx.workspaceDir : null,
    ctx && typeof ctx.workspaceRoot === 'string' ? ctx.workspaceRoot : null
  )
  const rawDeadline =
    (ctx && typeof ctx.runDeadlineAt === 'number' && Number.isFinite(ctx.runDeadlineAt) && ctx.runDeadlineAt > 0
      ? ctx.runDeadlineAt
      : null) ||
    (a && typeof a.__run_deadline_at === 'number' && Number.isFinite(a.__run_deadline_at) && a.__run_deadline_at > 0
      ? a.__run_deadline_at
      : null)
  return { runId, runDir, resumedFrom, workspaceRoot, runDeadlineAt: rawDeadline }
}

function _mProgressReadCmd(progressPath) {
  return `python3 -c "import json,os; p='${progressPath}'; print(json.load(open(p)).get('run_id','') if os.path.exists(p) else '')"`
}

async function _mReadLiveRunId(progressPath, phaseTitle) {
  const prompt = [
    `只读读取本轮工作流运行 ID（不修改任何文件）。`,
    `在 Bash 执行：\`${_mProgressReadCmd(progressPath)}\`，将输出的非空字符串作为 JSON 的 run_id 字段原样回传（输出为空则回传 null）。`,
  ].join('\n')
  const readOpts = {
    agentType: 'general-purpose',
    label: '读取运行ID',
    phase: phaseTitle || '读取运行ID',
    schema: _MODEL_RUN_ID_SCHEMA,
    checkFiles: false,
  }
  let res = await _mSafeAgent(prompt, readOpts)
  if (!res || typeof res.run_id !== 'string' || !res.run_id.trim()) {
    log('[modeling] 读取运行ID首次失败或返回空，重试一次')
    res = await _mSafeAgent(prompt, readOpts)
  }
  if (res && typeof res.run_id === 'string' && res.run_id.trim()) {
    return res.run_id.trim()
  }
  return null
}

async function _mResolveNextModelPath(W, T, baselinePath, recordPath, phaseTitle, label) {
  const nextCmd = [
    `python3 .agents/skills/dalton-model/scripts/model_edit.py next-path`,
    `--workspace-dir "${W}"`,
    `--ticker "${T}"`,
  ]
  if (baselinePath) nextCmd.push(`--baseline "${baselinePath}"`)
  const prompt = [
    `计算并绑定本轮模型输出路径（不修改任何现有模型文件）。`,
    `1) 在 Bash 运行：\`${nextCmd.join(' ')}\`，读取输出 JSON 的 next_path 字段（转为工作区相对路径，如 model/${T}-model-v01.xlsx）。`,
    `2) 将该绑定结果写入独立记录文件 ${recordPath}（JSON：{"next_path": "<路径>", "baseline_path": ${baselinePath ? JSON.stringify(baselinePath) : 'null'}}）。`,
    `返回 JSON：files（含 ${recordPath}）、summary、next_path。`,
  ].join('\n')
  const res = await _mSafeAgent(prompt, {
    agentType: 'general-purpose',
    label: label || '绑定输出路径',
    phase: phaseTitle || '绑定输出路径',
    schema: _MODEL_NEXT_PATH_SCHEMA,
  })
  if (!res || typeof res.next_path !== 'string') return null
  return _mNormPath(res.next_path, W)
}

async function _mProbeCandidateOnDisk(
  candidatePath,
  W,
  phaseTitle,
  label,
  expectedRunId = null,
  requireReceipt = true,
  progressPath = null,
  dispatchLabel = null,
  boundRunDir = null,
  boundResumedFrom = null,
  transitionReceiptPath = null,
  coordMapPath = null,
  priorVerifiedPair = null
) {
  const norm = _mNormPath(candidatePath, W)
  const wantRunId = typeof expectedRunId === 'string' && expectedRunId.trim() ? expectedRunId.trim() : ''
  const progNorm = _mNormPath(progressPath, W) || ''
  const dispLbl = typeof dispatchLabel === 'string' ? dispatchLabel.trim() : ''
  const runDirNorm = _mNormPath(boundRunDir, W) || ''
  const resumedFromNorm = _mNormPath(boundResumedFrom, W) || ''
  const trRcptNorm = _mNormPath(transitionReceiptPath, W) || ''
  const cmNorm = _mNormPath(coordMapPath, W) || ''
  const priorModelSha = priorVerifiedPair && _mValidSha(priorVerifiedPair.model_sha256)
  const priorCmSha = priorVerifiedPair && _mValidSha(priorVerifiedPair.coord_map_sha256)
  const priorReceiptRid =
    priorVerifiedPair && typeof priorVerifiedPair.receipt_run_id === 'string' && priorVerifiedPair.receipt_run_id.trim()
      ? priorVerifiedPair.receipt_run_id.trim()
      : null
  if (!norm) {
    return {
      verified: true,
      status: 'missing',
      exists: false,
      readable: false,
      model_sha256: null,
      coord_map_sha256: null,
      run_matched: false,
      receipt_run_id: null,
      unchanged_prior_pair: false,
    }
  }
  if (requireReceipt && !wantRunId) {
    log(`[modeling] ${label || '核验候选落盘'}缺少本轮 run_id，按未核验处理，不采纳候选`)
    return {
      verified: false,
      status: 'unverified',
      exists: false,
      readable: false,
      model_sha256: null,
      coord_map_sha256: null,
      run_matched: false,
      receipt_run_id: null,
      unchanged_prior_pair: false,
      error: 'missing_run_id',
      error_category: 'other',
      dispatch_error: dispLbl ? _mGetLastError(dispLbl) : null,
    }
  }
  // 确定性宿主机盘面核验：直接读发布回执与文件哈希，不派 LLM 子任务，不受子任务模型额度冷却影响
  if (typeof probeModelCandidate === 'function') {
    try {
      const hostRes = await probeModelCandidate({
        workspace_dir: W,
        candidate_path: norm,
        expected_run_id: wantRunId || null,
        require_receipt: Boolean(requireReceipt),
        progress_path: progNorm || null,
        dispatch_label: dispLbl || null,
        bound_run_dir: runDirNorm || null,
        bound_resumed_from: resumedFromNorm || null,
        transition_receipt_path: trRcptNorm || null,
        coord_map_path: cmNorm || null,
        prior_model_sha256: priorModelSha || null,
        prior_coord_map_sha256: priorCmSha || null,
        prior_receipt_run_id: priorReceiptRid || null,
      })
      if (hostRes && typeof hostRes === 'object') {
        const verified = Boolean(hostRes.verified)
        const ex = Boolean(hostRes.exists)
        const rd = ex && Boolean(hostRes.readable)
        const sha = rd ? _mValidSha(hostRes.model_sha256) : null
        const cmSha = _mValidSha(hostRes.coord_map_sha256)
        const runMatched = Boolean(wantRunId && hostRes.run_matched === true)
        return {
          verified,
          status: !verified ? 'unverified' : (!ex ? 'missing' : (rd && sha ? 'readable' : 'unreadable')),
          exists: ex,
          readable: rd && Boolean(sha),
          model_sha256: sha,
          coord_map_sha256: cmSha,
          run_matched: runMatched,
          receipt_run_id:
            typeof hostRes.receipt_run_id === 'string' && hostRes.receipt_run_id.trim()
              ? hostRes.receipt_run_id.trim()
              : null,
          actuals_prefill_applied:
            typeof hostRes.actuals_prefill_applied === 'boolean' ? hostRes.actuals_prefill_applied : null,
          unchanged_prior_pair: Boolean(hostRes.unchanged_prior_pair),
          error: hostRes.error || null,
          error_category: hostRes.error_category || (hostRes.error ? _mClassifyError(null, hostRes.error) : null),
          dispatch_error: hostRes.dispatch_error || (dispLbl ? _mGetLastError(dispLbl) : null),
        }
      }
    } catch (err) {
      const errText = String(err)
      log(`[modeling] 确定性候选核验异常（${label || '核验候选落盘'}）：${errText}`)
      return {
        verified: false,
        status: 'unverified',
        exists: false,
        readable: false,
        model_sha256: null,
        coord_map_sha256: null,
        run_matched: false,
        receipt_run_id: null,
        unchanged_prior_pair: false,
        error: errText,
        error_category: _mClassifyError('error', errText),
        dispatch_error: dispLbl ? _mGetLastError(dispLbl) : null,
      }
    }
  }
  const pyCode = [
    `import hashlib, json, pathlib, re, sys`,
    `sys.path.insert(0, '.agents/skills/dalton-model/scripts')`,
    `import model_readable, model_fingerprint, model_edit`,
    `p = pathlib.Path(sys.argv[1])`,
    `want_rid = sys.argv[2].strip() if len(sys.argv) > 2 else ''`,
    `prog_arg = sys.argv[3].strip() if len(sys.argv) > 3 else ''`,
    `disp_lbl = sys.argv[4].strip() if len(sys.argv) > 4 else ''`,
    `run_dir_arg = sys.argv[5].strip() if len(sys.argv) > 5 else ''`,
    `resumed_from_arg = sys.argv[6].strip() if len(sys.argv) > 6 else ''`,
    `tr_rcpt_arg = sys.argv[7].strip() if len(sys.argv) > 7 else ''`,
    `cm_arg = sys.argv[8].strip() if len(sys.argv) > 8 else ''`,
    `ex = p.is_file()`,
    `ok, _msg = model_readable.check_workbook_readable(p) if ex else (False, 'missing')`,
    `sha = model_fingerprint.file_sha256(p) if ok else None`,
    `run_matched = None`,
    `receipt_rid = None`,
    `if want_rid:`,
    `    allowed_rids = {want_rid}`,
    `    if disp_lbl and (run_dir_arg or prog_arg):`,
    `        try:`,
    `            ws_root = pathlib.Path('.').resolve()`,
    `            rfrom = ''`,
    `            this_dir = None`,
    `            if run_dir_arg:`,
    `                this_dir = pathlib.Path(run_dir_arg)`,
    `                rfrom = resumed_from_arg`,
    `            elif prog_arg:`,
    `                pp = pathlib.Path(prog_arg)`,
    `                prog = json.loads(pp.read_text(encoding='utf-8')) if pp.is_file() else None`,
    `                prog_rid = str(prog.get('run_id') or '').strip() if isinstance(prog, dict) else ''`,
    `                if isinstance(prog, dict) and (not prog_rid or prog_rid == want_rid):`,
    `                    rfrom = str(prog.get('resumed_from') or '').strip()`,
    `                    run_dir_raw = str(prog.get('run_dir') or '').strip()`,
    `                    if run_dir_raw:`,
    `                        this_dir = pathlib.Path(run_dir_raw)`,
    `                    elif rfrom:`,
    `                        this_dir = pathlib.Path(rfrom).parent / want_rid`,
    `            if rfrom and this_dir is not None:`,
    `                safe_lbl = re.sub(r'[^0-9A-Za-z_\\u4e00-\\u9fff.-]+', '_', disp_lbl)[:80] or 'dispatch'`,
    `                jf = this_dir / 'journal' / f'{safe_lbl}.json'`,
    `                was_replayed = False`,
    `                if jf.is_file() and jf.resolve().is_relative_to(ws_root):`,
    `                    jd = json.loads(jf.read_text(encoding='utf-8'))`,
    `                    ds = jd.get('dispatches') if isinstance(jd, dict) else None`,
    `                    if isinstance(ds, list) and ds and isinstance(ds[-1], dict):`,
    `                        last = ds[-1]`,
    `                        was_replayed = bool(last.get('status') == 'ok' and isinstance(last.get('resumed_from'), str) and last['resumed_from'].strip())`,
    `                if was_replayed:`,
    `                    cur_dir = rfrom`,
    `                    visited = set()`,
    `                    hops = 0`,
    `                    while cur_dir and hops < 32:`,
    `                        nd = cur_dir.strip().rstrip('/')`,
    `                        if not nd or nd in visited:`,
    `                            break`,
    `                        visited.add(nd)`,
    `                        hops += 1`,
    `                        dp = pathlib.Path(nd)`,
    `                        if not dp.is_dir() or not dp.resolve().is_relative_to(ws_root):`,
    `                            break`,
    `                        anc_rid = None`,
    `                        nxt = None`,
    `                        for meta_name, rid_k in (('resume.json', 'task_id'), ('status.json', 'run_id')):`,
    `                            mf = dp / meta_name`,
    `                            if mf.is_file():`,
    `                                try:`,
    `                                    md = json.loads(mf.read_text(encoding='utf-8'))`,
    `                                    if isinstance(md, dict):`,
    `                                        if not anc_rid and isinstance(md.get(rid_k), str) and md[rid_k].strip():`,
    `                                            anc_rid = md[rid_k].strip()`,
    `                                        if not nxt and isinstance(md.get('resumed_from'), str) and md['resumed_from'].strip():`,
    `                                            nxt = md['resumed_from'].strip()`,
    `                                except Exception:`,
    `                                    pass`,
    `                        if not anc_rid and dp.name:`,
    `                            anc_rid = dp.name`,
    `                        if anc_rid:`,
    `                            allowed_rids.add(anc_rid)`,
    `                        if not nxt and (dp / 'journal').is_dir():`,
    `                            for ajf in sorted((dp / 'journal').glob('*.json')):`,
    `                                try:`,
    `                                    ajd = json.loads(ajf.read_text(encoding='utf-8'))`,
    `                                    for ent in (ajd.get('dispatches') or []) if isinstance(ajd, dict) else []:`,
    `                                        if isinstance(ent, dict) and isinstance(ent.get('resumed_from'), str) and ent['resumed_from'].strip():`,
    `                                            nxt = ent['resumed_from'].strip()`,
    `                                            break`,
    `                                except Exception:`,
    `                                    continue`,
    `                                if nxt:`,
    `                                    break`,
    `                        cur_dir = nxt`,
    `        except Exception:`,
    `            pass`,
    `    run_matched = False`,
    `    if ok and sha:`,
    `        rp = model_edit.publish_receipt_path(p)`,
    `        if rp.is_file():`,
    `            try:`,
    `                ws_root_tr = pathlib.Path('.').resolve()`,
    `                rd = json.loads(rp.read_text(encoding='utf-8'))`,
    `                receipt_rid = rd.get('run_id') if isinstance(rd, dict) else None`,
    `                r_sha = str(rd.get('candidate_sha256') or '').strip().lower() if isinstance(rd, dict) else ''`,
    `                r_abs = rd.get('candidate_abs_path') if isinstance(rd, dict) else None`,
    `                r_rel = str(rd.get('candidate_path') or '').lstrip('./') if isinstance(rd, dict) else ''`,
    `                path_ok = (r_rel == sys.argv[1].lstrip('./')) or (isinstance(r_abs, str) and pathlib.Path(r_abs).resolve() == p.resolve())`,
    `                cm_sha = None`,
    `                r_cm_sha = ''`,
    `                cm_meta_ok = True`,
    `                if cm_arg:`,
    `                    cm_meta_ok = False`,
    `                    cmp = pathlib.Path(cm_arg)`,
    `                    if cmp.is_file() and cmp.resolve().is_relative_to(ws_root_tr):`,
    `                        cm_raw = cmp.read_bytes()`,
    `                        cm_sha = hashlib.sha256(cm_raw).hexdigest().lower()`,
    `                        cm_doc = json.loads(cm_raw.decode('utf-8'))`,
    `                        r_cm_sha = str(rd.get('coord_map_sha256') or '').strip().lower() if isinstance(rd, dict) else ''`,
    `                        r_cm_rel = str(rd.get('coord_map_path') or '').lstrip('./') if isinstance(rd, dict) else ''`,
    `                        r_cm_abs = rd.get('coord_map_abs_path') if isinstance(rd, dict) else None`,
    `                        cm_path_ok = (r_cm_rel == cm_arg.lstrip('./')) or (isinstance(r_cm_abs, str) and pathlib.Path(r_cm_abs).resolve() == cmp.resolve())`,
    `                        cm_rid = str(cm_doc.get('run_id') or '').strip() if isinstance(cm_doc, dict) else ''`,
    `                        cm_cand_sha = str(cm_doc.get('candidate_sha256') or '').strip().lower() if isinstance(cm_doc, dict) else ''`,
    `                        cm_meta_ok = bool(isinstance(cm_doc, dict) and cm_rid in allowed_rids and cm_path_ok and cm_cand_sha == sha.lower() and bool(re.fullmatch(r'[0-9a-f]{64}', r_cm_sha)))`,
    `                sha_ok = (r_sha == sha.lower()) and (not cm_arg or (cm_meta_ok and r_cm_sha == cm_sha))`,
    `                if not sha_ok and r_sha and (not cm_arg or cm_meta_ok):`,
    `                    pt = rd.get('pending_transition') if isinstance(rd, dict) else None`,
    `                    if isinstance(pt, dict) and str(pt.get('pre_model_sha256') or '').strip().lower() == r_sha and str(pt.get('post_model_sha256') or '').strip().lower() == sha.lower():`,
    `                        if not cm_arg:`,
    `                            sha_ok = True`,
    `                        else:`,
    `                            pt_pre_cm = str(pt.get('pre_coord_map_sha256') or '').strip().lower()`,
    `                            pt_post_cm = str(pt.get('post_coord_map_sha256') or '').strip().lower()`,
    `                            if bool(re.fullmatch(r'[0-9a-f]{64}', pt_pre_cm)) and bool(re.fullmatch(r'[0-9a-f]{64}', pt_post_cm)) and pt_pre_cm == r_cm_sha and pt_post_cm == cm_sha:`,
    `                                sha_ok = True`,
    `                if not sha_ok and r_sha and (not cm_arg or cm_meta_ok):`,
    `                    tr_paths = []`,
    `                    if tr_rcpt_arg:`,
    `                        tr_paths.append(pathlib.Path(tr_rcpt_arg))`,
    `                    pt = rd.get('pending_transition') if isinstance(rd, dict) else None`,
    `                    if isinstance(pt, dict) and isinstance(pt.get('transition_receipt_path'), str) and pt['transition_receipt_path'].strip():`,
    `                        tr_paths.append(pathlib.Path(pt['transition_receipt_path'].strip()))`,
    `                    for trp in tr_paths:`,
    `                        if sha_ok:`,
    `                            break`,
    `                        try:`,
    `                            if not trp.is_file() or not trp.resolve().is_relative_to(ws_root_tr):`,
    `                                continue`,
    `                            tr_doc = json.loads(trp.read_text(encoding='utf-8'))`,
    `                            if not isinstance(tr_doc, dict):`,
    `                                continue`,
    `                            rec_name = str(tr_doc.get('model_name') or '').strip()`,
    `                            if rec_name and rec_name != p.name:`,
    `                                continue`,
    `                            raw_trs = tr_doc.get('transitions')`,
    `                            trs = [t for t in raw_trs if isinstance(t, dict)] if isinstance(raw_trs, list) else []`,
    `                            if not trs and tr_doc.get('pre_snapshot_model_sha256') and tr_doc.get('post_snapshot_model_sha256'):`,
    `                                trs = [{'pre_model_sha256': tr_doc.get('pre_snapshot_model_sha256'), 'post_model_sha256': tr_doc.get('post_snapshot_model_sha256'), 'pre_coord_map_sha256': tr_doc.get('pre_snapshot_coord_map_sha256') or tr_doc.get('pre_coord_map_sha256'), 'post_coord_map_sha256': tr_doc.get('post_snapshot_coord_map_sha256') or tr_doc.get('post_coord_map_sha256')}]`,
    `                            if cm_arg:`,
    `                                frontier = {(r_sha, r_cm_sha)}`,
    `                                for t in trs:`,
    `                                    pre_m = str(t.get('pre_model_sha256') or '').strip().lower()`,
    `                                    post_m = str(t.get('post_model_sha256') or '').strip().lower()`,
    `                                    pre_cm = str(t.get('pre_coord_map_sha256') or '').strip().lower()`,
    `                                    post_cm = str(t.get('post_coord_map_sha256') or '').strip().lower()`,
    `                                    if not pre_m or not post_m or not pre_cm or not post_cm:`,
    `                                        continue`,
    `                                    adds = set()`,
    `                                    for fm, fcm in frontier:`,
    `                                        if fm == pre_m and fcm == pre_cm:`,
    `                                            adds.add((post_m, post_cm))`,
    `                                    frontier.update(adds)`,
    `                                if (sha.lower(), cm_sha) in frontier:`,
    `                                    sha_ok = True`,
    `                            else:`,
    `                                frontier = {r_sha}`,
    `                                for t in trs:`,
    `                                    pre_m = str(t.get('pre_model_sha256') or '').strip().lower()`,
    `                                    post_m = str(t.get('post_model_sha256') or '').strip().lower()`,
    `                                    if pre_m and pre_m in frontier and post_m:`,
    `                                        frontier.add(post_m)`,
    `                                if sha.lower() in frontier:`,
    `                                    sha_ok = True`,
    `                        except Exception:`,
    `                            continue`,
    `                run_matched = bool(receipt_rid in allowed_rids and sha_ok and path_ok and (not cm_arg or cm_meta_ok))`,
    `            except Exception:`,
    `                run_matched = False`,
    `print(json.dumps({'path': sys.argv[1], 'exists': ex, 'readable': bool(ok), 'model_sha256': sha, 'run_matched': run_matched, 'receipt_run_id': receipt_rid}))`,
  ].join('\n')
  const prompt = [
    `只读核验候选模型 ${norm} 是否已落盘、可读${wantRunId ? `且由本轮（run_id=${wantRunId}，或经日志复用的续跑链）发布` : ''}（不修改任何文件）。`,
    `在 Bash 执行：\n\`\`\`bash\npython3 - "${norm}" "${wantRunId}" "${progNorm}" "${dispLbl}" "${runDirNorm}" "${resumedFromNorm}" "${trRcptNorm}" "${cmNorm}" <<'PY'\n${pyCode}\nPY\n\`\`\`\n将输出 JSON 的 path、exists、readable、model_sha256、run_matched、receipt_run_id 字段原样回传。`,
  ].join('\n')
  const probeOpts = {
    agentType: 'dalton-evidence',
    label: label || '核验候选落盘',
    phase: phaseTitle || '核验候选落盘',
    schema: _MODEL_DISK_PROBE_SCHEMA,
    checkFiles: false,
  }
  let res = await _mSafeAgent(prompt, probeOpts)
  let probeErr = !res || typeof res !== 'object' ? _mGetLastError(probeOpts.label) : null
  if ((!res || typeof res !== 'object') && (!probeErr || probeErr.category !== 'quota_exhausted')) {
    log(`[modeling] ${probeOpts.label}首次失败或无返回，重试一次`)
    res = await _mSafeAgent(prompt, probeOpts)
    probeErr = !res || typeof res !== 'object' ? _mGetLastError(probeOpts.label) : null
  }
  if (!res || typeof res !== 'object') {
    const errCat = probeErr ? probeErr.category : 'timeout'
    return {
      verified: false,
      status: 'unverified',
      exists: false,
      readable: false,
      model_sha256: null,
      run_matched: false,
      receipt_run_id: null,
      error: probeErr ? probeErr.error : null,
      error_category: errCat,
      dispatch_error: dispLbl ? _mGetLastError(dispLbl) : null,
    }
  }
  const ex = Boolean(res.exists)
  const rd = ex && Boolean(res.readable)
  const sha = rd ? _mValidSha(res.model_sha256) : null
  const runMatched = Boolean(wantRunId && res.run_matched === true)
  return {
    verified: true,
    status: !ex ? 'missing' : (rd && sha ? 'readable' : 'unreadable'),
    exists: ex,
    readable: rd && Boolean(sha),
    model_sha256: sha,
    coord_map_sha256: _mValidSha(res.coord_map_sha256),
    run_matched: runMatched,
    receipt_run_id: typeof res.receipt_run_id === 'string' && res.receipt_run_id.trim() ? res.receipt_run_id.trim() : null,
    unchanged_prior_pair: false,
    error: null,
    error_category: null,
    dispatch_error: dispLbl ? _mGetLastError(dispLbl) : null,
  }
}

async function _mVerifyTerminalLedgerOnDisk(opts) {
  const W = opts.workspaceDir || '.'
  const workspaceRoot = opts.workspaceRoot || null
  const ledgerNorm = _mNormPath(opts.ledgerPath, W, workspaceRoot)
  const candNorm = _mNormPath(opts.candidatePath, W, workspaceRoot)
  const remNorm = _mNormPath(opts.remPath, W, workspaceRoot)
  const wantRunId = typeof opts.expectedRunId === 'string' && opts.expectedRunId.trim() ? opts.expectedRunId.trim() : null
  const wantModelSha = _mValidSha(opts.expectedModelSha)
  const wantStatus =
    opts.expectedStatus === 'pass' || opts.expectedStatus === 'delivered_with_open_issues'
      ? opts.expectedStatus
      : null
  const repRunId = typeof opts.reportedRunId === 'string' && opts.reportedRunId.trim() ? opts.reportedRunId.trim() : null
  const repModelSha = _mValidSha(opts.reportedModelSha)

  if (!candNorm || candNorm.startsWith('/') || !ledgerNorm || ledgerNorm.startsWith('/')) {
    return {
      ok: false,
      model_sha256: wantModelSha,
      run_id: wantRunId,
      final_status: null,
      reason: '终态账本或候选模型路径无效，无法核验交付一致性',
    }
  }
  if (wantRunId && repRunId && repRunId !== wantRunId) {
    return {
      ok: false,
      model_sha256: wantModelSha,
      run_id: wantRunId,
      final_status: null,
      reason: `子任务回传的 run_id（${repRunId}）与服务端固定 run_id（${wantRunId}）不一致，停止交付`,
    }
  }
  if (wantModelSha && repModelSha && repModelSha !== wantModelSha) {
    return {
      ok: false,
      model_sha256: wantModelSha,
      run_id: wantRunId,
      final_status: null,
      reason: `子任务回传的模型哈希（${repModelSha.slice(0, 12)}）与最终实测哈希（${wantModelSha.slice(0, 12)}）不一致，停止交付`,
    }
  }

  if (typeof probeModelCandidate === 'function') {
    try {
      const hostRes = await probeModelCandidate({
        workspace_dir: W,
        candidate_path: candNorm,
        expected_run_id: wantRunId || null,
        require_receipt: false,
        ledger_path: ledgerNorm,
        expected_model_sha256: wantModelSha || null,
        expected_final_status: wantStatus || null,
        remaining_issues_path: remNorm || null,
      })
      if (!hostRes || typeof hostRes !== 'object' || !hostRes.verified) {
        return {
          ok: false,
          model_sha256: wantModelSha,
          run_id: wantRunId,
          final_status: null,
          reason: `交付前终态账本直读核验失败（${(hostRes && hostRes.error) || 'unverified'}），停止交付`,
        }
      }
      const liveSha = hostRes.readable ? _mValidSha(hostRes.model_sha256) : null
      const ledgerSha = _mValidSha(hostRes.ledger_final_model_sha256)
      const ledgerPathBound = _mNormPath(hostRes.ledger_final_model_path, W, workspaceRoot)
      const ledgerRid =
        typeof hostRes.ledger_run_id === 'string' && hostRes.ledger_run_id.trim()
          ? hostRes.ledger_run_id.trim()
          : null
      const ledgerStatus =
        hostRes.ledger_final_status === 'pass' || hostRes.ledger_final_status === 'delivered_with_open_issues'
          ? hostRes.ledger_final_status
          : null

      const matched = Boolean(
        hostRes.ledger_matched === true &&
          liveSha &&
          ledgerSha &&
          ledgerSha === liveSha &&
          (!wantModelSha || liveSha === wantModelSha) &&
          ledgerPathBound === candNorm &&
          (!wantRunId || ledgerRid === wantRunId) &&
          ledgerStatus &&
          (!wantStatus || ledgerStatus === wantStatus)
      )
      if (!matched) {
        const errCode = hostRes.ledger_error || 'ledger_mismatch'
        return {
          ok: false,
          model_sha256: liveSha || wantModelSha,
          run_id: wantRunId,
          final_status: ledgerStatus,
          reason: `交付前终态账本核验未通过（${errCode}）：账本 run_id、候选路径或哈希与最终实测不一致，停止交付`,
        }
      }
      return {
        ok: true,
        model_sha256: liveSha,
        run_id: wantRunId || ledgerRid || null,
        final_status: ledgerStatus,
        failed_stages: Array.isArray(hostRes.ledger_failed_stages)
          ? hostRes.ledger_failed_stages.filter((s) => typeof s === 'string' && s.trim())
          : null,
        reason: null,
      }
    } catch (err) {
      return {
        ok: false,
        model_sha256: wantModelSha,
        run_id: wantRunId,
        final_status: null,
        reason: `交付前终态账本直读异常（${String(err)}），停止交付`,
      }
    }
  }

  return {
    ok: true,
    model_sha256: wantModelSha || repModelSha || null,
    run_id: wantRunId || repRunId || null,
    final_status: wantStatus,
    failed_stages: null,
    reason: null,
  }
}

async function _mProbeConsensusOnDisk(consensusJsonPath, consensusMdPath, expectedModelSha, W, phaseTitle, label) {
  const jNorm = _mNormPath(consensusJsonPath, W)
  const mNorm = _mNormPath(consensusMdPath, W)
  const wantSha = _mValidSha(expectedModelSha)
  if (!jNorm || !mNorm || !wantSha) {
    return { json_ok: false, md_ok: false, matched: false }
  }
  const pyCode = [
    `import json, pathlib, sys`,
    `jp, mp, sha = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), sys.argv[3].lower()`,
    `j_ok = False`,
    `if jp.is_file() and jp.stat().st_size > 0:`,
    `    try: j_ok = str(json.loads(jp.read_text(encoding='utf-8')).get('model_sha256') or '').lower() == sha`,
    `    except Exception: j_ok = False`,
    `m_ok = mp.is_file() and mp.stat().st_size > 0 and (sha[:12] in mp.read_text(encoding='utf-8', errors='replace').lower())`,
    `print(json.dumps({'path': sys.argv[1], 'json_ok': j_ok, 'md_ok': m_ok, 'matched': bool(j_ok and m_ok)}))`,
  ].join('\n')
  const prompt = [
    `只读核验一致预期差异产物 ${jNorm} 与 ${mNorm} 是否已按模型哈希 ${wantSha} 落盘（不修改任何文件）。`,
    `在 Bash 执行：\n\`\`\`bash\npython3 - "${jNorm}" "${mNorm}" "${wantSha}" <<'PY'\n${pyCode}\nPY\n\`\`\`\n将输出 JSON 的 path、json_ok、md_ok、matched 原样回传。`,
  ].join('\n')
  const res = await _mSafeAgent(prompt, {
    agentType: 'dalton-evidence',
    label: label || '核验差异表落盘',
    phase: phaseTitle || '核验差异表落盘',
    schema: _MODEL_CONSENSUS_PROBE_SCHEMA,
    checkFiles: false,
  })
  if (!res || typeof res !== 'object') {
    return { json_ok: false, md_ok: false, matched: false }
  }
  return {
    json_ok: Boolean(res.json_ok),
    md_ok: Boolean(res.md_ok),
    matched: Boolean(res.matched) && Boolean(res.json_ok) && Boolean(res.md_ok),
  }
}

async function _mProbeReportSyncOnDisk(reportPath, nextModelPath, nextModelSha, extraSyncPaths, W, phaseTitle, label) {
  const rNorm = _mNormPath(reportPath, W)
  const mNorm = _mNormPath(nextModelPath, W)
  const mSha = _mValidSha(nextModelSha) || ''
  if (!rNorm || !mNorm) {
    return { exists: false, synced: false, report_sha256: null }
  }
  const extras = (Array.isArray(extraSyncPaths) ? extraSyncPaths : [])
    .map((p) => _mNormPath(p, W))
    .filter(Boolean)
  const pyCode = [
    `import hashlib, json, pathlib, re, sys`,
    `rp, mp, msha = pathlib.Path(sys.argv[1]), sys.argv[2].lstrip('./'), sys.argv[3].lower()`,
    `extras = json.loads(sys.argv[4])`,
    `ex = rp.is_file() and rp.stat().st_size > 0`,
    `rsha = hashlib.sha256(rp.read_bytes()).hexdigest() if ex else None`,
    `path_re = re.compile(r'(?<![A-Za-z0-9_./\\\\-])(?:\\./)?' + re.escape(mp) + r'(?![A-Za-z0-9_./\\\\-])')`,
    `def _md_synced(raw):`,
    `    clean = re.sub(r'<!--.*?-->', '', raw, flags=re.S).split('<!--', 1)[0]`,
    `    refs = [re.sub(r'^(?:\\./)+', '', r) for r in re.findall(r'model:([^\\s!#()\\[\\]<>\"\\x27\\x60]+\\.xlsx)[!#]', clean, re.I)]`,
    `    return all(r == mp for r in refs) and (bool(refs) or bool(path_re.search(clean)))`,
    `synced = False`,
    `if ex:`,
    `    txt = rp.read_text(encoding='utf-8', errors='replace')`,
    `    report_ok = _md_synced(txt)`,
    `    extras_ok = True`,
    `    for ep_s in extras:`,
    `        ep = pathlib.Path(ep_s)`,
    `        if not ep.is_file() or ep.stat().st_size == 0:`,
    `            extras_ok = False; break`,
    `        if ep_s.lower().endswith('.json'):`,
    `            try:`,
    `                d = json.loads(ep.read_text(encoding='utf-8'))`,
    `                if str(d.get('path') or '').lstrip('./') != mp or (msha and str(d.get('sha256') or '').lower() != msha):`,
    `                    extras_ok = False; break`,
    `            except Exception:`,
    `                extras_ok = False; break`,
    `        else:`,
    `            etxt = ep.read_text(encoding='utf-8', errors='replace')`,
    `            if not _md_synced(etxt):`,
    `                extras_ok = False; break`,
    `    synced = bool(report_ok and extras_ok)`,
    `print(json.dumps({'path': sys.argv[1], 'exists': ex, 'synced': synced, 'report_sha256': rsha}))`,
  ].join('\n')
  const prompt = [
    `只读核验报告 ${rNorm}（及元数据 ${extras.length ? extras.join('、') : '无'}）是否已同步指向 ${mNorm} 并实测报告 SHA-256（不修改任何文件）。`,
    `在 Bash 执行：\n\`\`\`bash\npython3 - "${rNorm}" "${mNorm}" "${mSha}" '${JSON.stringify(extras)}' <<'PY'\n${pyCode}\nPY\n\`\`\`\n将输出 JSON 的 path、exists、synced、report_sha256 原样回传。`,
  ].join('\n')
  const res = await _mSafeAgent(prompt, {
    agentType: 'dalton-evidence',
    label: label || '核验报告同步落盘',
    phase: phaseTitle || '核验报告同步落盘',
    schema: _MODEL_REPORT_SYNC_PROBE_SCHEMA,
    checkFiles: false,
  })
  if (!res || typeof res !== 'object') {
    return { exists: false, synced: false, report_sha256: null }
  }
  return {
    exists: Boolean(res.exists),
    synced: Boolean(res.exists) && Boolean(res.synced),
    report_sha256: _mValidSha(res.report_sha256),
  }
}

const _FC_BUILD_REQUIRED_SHEETS_JS = [
  'Cover',
  'Facts',
  'Revenue Model',
  'Income Statement',
  'Cash Flow Statement',
  'Balance Sheet',
  'Scenarios',
  'Guidance vs Actual',
  'Street vs House',
  'DCF Inputs',
  'DCF',
  'Sensitivity Analysis',
  'Comparable Companies',
  'Valuation Summary',
  'Checks',
]
const _FC_UPDATE_REQUIRED_SHEETS_JS = ['Facts', 'Guidance vs Actual', 'Street vs House', 'Checks']

function _mComputeMissingFullCoverageSheets(sheetNames, mode) {
  const lowered = new Set(
    (Array.isArray(sheetNames) ? sheetNames : [])
      .filter((s) => typeof s === 'string' && s.trim())
      .map((s) => s.trim().toLowerCase())
  )
  const missing = []
  const effMode = String(mode || 'update').trim().toLowerCase()
  if (effMode === 'build') {
    let hasChangelog = false
    for (const n of lowered) {
      if (n.includes('readme') || n.includes('change')) {
        hasChangelog = true
        break
      }
    }
    if (!hasChangelog) missing.push('README & Changelog')
    for (const req of _FC_BUILD_REQUIRED_SHEETS_JS) {
      if (!lowered.has(req.toLowerCase())) missing.push(req)
    }
  } else {
    for (const req of _FC_UPDATE_REQUIRED_SHEETS_JS) {
      if (!lowered.has(req.toLowerCase())) missing.push(req)
    }
  }
  return missing
}

async function verifyFullCoverageSheetsOnDisk(ctx) {
  const W = ctx.workspaceDir || '.'
  const candidatePath = _mNormPath(ctx.candidatePath, W)
  const effMode = String(ctx.mode || 'update').trim().toLowerCase() === 'build' ? 'build' : 'update'
  const priorMissing = Array.isArray(ctx.priorMissing)
    ? ctx.priorMissing.filter((s) => typeof s === 'string' && s.trim())
    : []
  const phaseTitle = ctx.phaseLabel || '建模'

  if (!candidatePath) {
    return { status: 'unverified', missing_required_sheets: priorMissing, sheet_names: [] }
  }

  const prompt = [
    `只读独立核验完整覆盖候选模型 ${candidatePath} 的必需工作表（不修改任何文件，不依赖前序检查子任务回传）。`,
    `在 Bash 执行：\`python3 .agents/skills/dalton-model/scripts/model_check.py check-sheets --candidate "${candidatePath}" --workflow full-coverage --mode "${effMode}"\`。`,
    `将脚本输出的 JSON 原样回传（含 candidate_path、status、sheet_names、missing_required_sheets、summary）。`,
  ].join('\n')

  const probe = await _mSafeAgent(prompt, {
    agentType: 'dalton-evidence',
    label: '完整覆盖页签核验',
    phase: phaseTitle,
    schema: _MODEL_SHEET_GATE_SCHEMA,
    checkFiles: false,
  })

  if (!probe || typeof probe !== 'object') {
    return {
      status: priorMissing.length > 0 ? 'missing' : 'unverified',
      missing_required_sheets: priorMissing,
      sheet_names: [],
    }
  }

  const sheetNames = Array.isArray(probe.sheet_names)
    ? probe.sheet_names.filter((s) => typeof s === 'string' && s.trim())
    : []
  const probeMissing = Array.isArray(probe.missing_required_sheets)
    ? probe.missing_required_sheets.filter((s) => typeof s === 'string' && s.trim())
    : []
  const jsMissing = sheetNames.length > 0 ? _mComputeMissingFullCoverageSheets(sheetNames, effMode) : []

  const diskMissing = []
  for (const s of [...probeMissing, ...jsMissing]) {
    _mPushUnique(diskMissing, s)
  }

  if (diskMissing.length > 0 || probe.status === 'missing') {
    return {
      status: 'missing',
      missing_required_sheets: diskMissing.length > 0 ? diskMissing : priorMissing,
      sheet_names: sheetNames,
    }
  }

  if (probe.status === 'complete' && sheetNames.length > 0) {
    // 读盘结果为 complete 且表名核验无缺表时，不并入前序子任务回传的 missing_required_sheets
    return {
      status: 'complete',
      missing_required_sheets: [],
      sheet_names: sheetNames,
    }
  }

  // 探针返回 unverified 或无表名时，仅用 priorMissing 区分缺表与未核验
  if (priorMissing.length > 0) {
    return {
      status: 'missing',
      missing_required_sheets: priorMissing,
      sheet_names: sheetNames,
    }
  }

  return {
    status: 'unverified',
    missing_required_sheets: [],
    sheet_names: sheetNames,
  }
}

/* DALTON_CAP:estimates */
function _mConsensusSourceHint() {
  /* DALTON_CAP:batch4_connectors */
  return '一致预期调用 tools.dalton_estimates.consensus(ticker=...) 获取，并按需检索卖方报告；原始数据存 data/consensus/<YYYY-MM-DD_HHMM>.json，存好后按 .agents/skills/dalton-model/references/sanity-check.md §1 换成 data/consensus/<YYYY-MM-DD_HHMM>_items.json，consensus_path 返回这个比对文件。';
  /* DALTON_CAP_ELSE */
  return '一致预期按能力调用 researchdata.finance(route="estimates", ticker=...) 获取，并按需检索卖方报告；原始数据存 data/consensus/<YYYY-MM-DD_HHMM>.json，存好后按 .agents/skills/dalton-model/references/sanity-check.md §1 换成 data/consensus/<YYYY-MM-DD_HHMM>_items.json，consensus_path 返回这个比对文件。';
  /* /DALTON_CAP */
}
/* DALTON_CAP_ELSE */
function _mConsensusSourceHint() {
  return '一致预期调用公开行情工具 yf_analysis.get_revenue_estimates / yf_analysis.get_earnings_estimates（可用时补充 fundamentals.get_analyst_estimates）获取；原始数据存 data/consensus/<YYYY-MM-DD_HHMM>.json，存好后按 .agents/skills/dalton-model/references/sanity-check.md §1 换成 data/consensus/<YYYY-MM-DD_HHMM>_items.json，consensus_path 返回这个比对文件。'
}
/* /DALTON_CAP */

/* DALTON_CAP:cn_hk */
function _mActualsSourceHint() {
  /* DALTON_CAP:batch4_connectors */
  return '美股定期报告（10-Q/10-K/20-F，即季报、年报、外国发行人年报）与业绩新闻稿（8-K/6-K 临时报告附件 EX-99.1）调用公开工具 dalton_sec（get_financials、get_company_facts、get_filing_attachments、list_filings）存入 data/filings/<TICKER>/<期间>/，或读取工作区 work/uploads/、data/filings/ 中已有的披露文件（含公开网页抓取保存的港交所公告、年报、中报）。仅有 PDF〔便携式文档格式〕文件时，先转为保留表格结构的 Markdown 或 HTML 存入 data/filings/<TICKER>/<期间>/，或在 snapshot 命令中用 --table 显式传入。港股与 A 股法定公告原文可调用 dalton_cnhk.filings 获取并存盘（仅用公告原文）。'
  /* DALTON_CAP_ELSE */
  /* DALTON_CAP:researchdata_bridge */
  return '美股定期报告（10-Q/10-K/20-F，即季报、年报、外国发行人年报）与业绩新闻稿（8-K/6-K 临时报告附件 EX-99.1）调用公开工具 dalton_sec（get_financials、get_company_facts、get_filing_attachments、list_filings）存入 data/filings/<TICKER>/<期间>/，或读取工作区 work/uploads/、data/filings/ 中已有的披露文件（含公开网页抓取保存的港交所公告、年报、中报）。仅有 PDF〔便携式文档格式〕文件时，先转为保留表格结构的 Markdown 或 HTML 存入 data/filings/<TICKER>/<期间>/，或在 snapshot 命令中用 --table 显式传入。港股与 A 股法定公告原文可调用 researchdata.finance(route="cn-hk", operation="filings", ...) 获取并存盘（仅用公告原文）。'
  /* DALTON_CAP_ELSE */
  return '美股定期报告（10-Q/10-K/20-F，即季报、年报、外国发行人年报）与业绩新闻稿（8-K/6-K 临时报告附件 EX-99.1）调用公开工具 dalton_sec（get_financials、get_company_facts、get_filing_attachments、list_filings）存入 data/filings/<TICKER>/<期间>/，或读取工作区 work/uploads/、data/filings/ 中已有的披露文件（含公开网页抓取保存的港交所公告、年报、中报）。仅有 PDF〔便携式文档格式〕文件时，先转为保留表格结构的 Markdown 或 HTML 存入 data/filings/<TICKER>/<期间>/，或在 snapshot 命令中用 --table 显式传入。'
  /* /DALTON_CAP */
  /* /DALTON_CAP */
}
/* DALTON_CAP_ELSE */
function _mActualsSourceHint() {
  return '美股定期报告（10-Q/10-K/20-F，即季报、年报、外国发行人年报）与业绩新闻稿（8-K/6-K 临时报告附件 EX-99.1）调用公开工具 dalton_sec（get_financials、get_company_facts、get_filing_attachments、list_filings）存入 data/filings/<TICKER>/<期间>/，或读取工作区 work/uploads/、data/filings/ 中已有的披露文件（含公开网页抓取保存的港交所公告、年报、中报）。仅有 PDF〔便携式文档格式〕文件时，先转为保留表格结构的 Markdown 或 HTML 存入 data/filings/<TICKER>/<期间>/，或在 snapshot 命令中用 --table 显式传入。'
}
/* /DALTON_CAP */

function _mEmptyActuals(reason) {
  return {
    used: false,
    period: null,
    period_end: null,
    filled_cells: null,
    derived_cells: null,
    pending_rows: null,
    report_path: null,
    skipped_reason: typeof reason === 'string' && reason.trim() ? reason.trim() : null,
  }
}

async function writeFallbackLedger(ctx) {
  const W = ctx.workspaceDir || '.'
  const T = String(ctx.ticker || '').trim().toUpperCase()
  const R = ctx.researchDir
  const progressPath = ctx.progressPath || `${R}/.progress.json`
  const wfName = ctx.workflow || 'company-model'
  const kind = ctx.kind || 'modeling'
  const candidatePath = _mNormPath(ctx.candidatePath, W)
  const baselinePath = _mNormPath(ctx.baselinePath, W)
  const failedStages = Array.isArray(ctx.failedStages) && ctx.failedStages.length ? ctx.failedStages.slice() : ['check']
  const serverRun = _mServerBoundRunContext(ctx)
  const runId = serverRun.runId || (ctx.runId && String(ctx.runId).trim() ? String(ctx.runId).trim() : null)
  const fixRounds = typeof ctx.fixRounds === 'number' ? ctx.fixRounds : null
  const reason = ctx.reason || '检查、复算或笔记子任务超时或返回空'
  const phaseTitle = ctx.phaseLabel || '写入降级账本'

  // Never invoke write-ledger when there is no readable candidate on disk (prevents --candidate "null").
  if (!candidatePath) {
    return {
      ok: false,
      final_status: 'failed_unusable',
      ledger_path: null,
      remaining_issues_path: null,
      model_sha256: null,
      run_id: runId,
      failed_stages: failedStages,
      artifacts: [],
    }
  }

  const ledgerPath = `${R}/model_dump/model-verification.json`
  const remPath = `${R}/model_dump/remaining-issues.md`
  const failedArg = failedStages.join(',')

  const runIdStep = runId
    ? `本次工作流 run_id 为 "${runId}"，命令参数传入 --run-id "${runId}"。`
    : `先在 Bash 中读取进度文件获取 run_id：\`${_mProgressReadCmd(progressPath)}\`；若输出非空，将结果传入 --run-id，并在返回 JSON 的 run_id 字段原样回传（为空则回传 null）。`

  const cmdParts = [
    `python3 .agents/skills/dalton-model/scripts/model_check.py write-ledger`,
    `--workspace "${W}"`,
    `--ticker "${T}"`,
    `--research-dir "${R}"`,
    `--candidate "${candidatePath}"`,
    `--kind "${kind}"`,
    `--failed-stages "${failedArg}"`,
    `--workflow "${wfName}"`,
  ]
  if (ctx.mode === 'build' || ctx.mode === 'update') cmdParts.push(`--mode "${ctx.mode}"`)
  const effFallbackEnabled =
    Array.isArray(ctx.enabledStages) && ctx.enabledStages.length
      ? ctx.enabledStages
      : ['check', 'consensus']
  cmdParts.push(`--enabled-stages "${effFallbackEnabled.join(',')}"`)
  if (baselinePath) cmdParts.push(`--baseline "${baselinePath}"`)
  if (fixRounds !== null) cmdParts.push(`--fix-rounds ${fixRounds}`)
  if (runId) cmdParts.push(`--run-id "${runId}"`)
  cmdParts.push(`--reason "${String(reason).replace(/"/g, "'")}"`)
  const hasFallbackReview = Boolean(
    ctx.reviewResult &&
    typeof ctx.reviewResult === 'object' &&
    (ctx.reviewResult.verdict === 'pass' || ctx.reviewResult.verdict === 'revise')
  )
  const tmpReviewJsonPath = `${R}/model_dump/.tmp_review_result.json`
  let reviewWriteStep = ''
  if (hasFallbackReview) {
    cmdParts.push(`--review-json "${tmpReviewJsonPath}"`)
    if (ctx.reviewMode) cmdParts.push(`--review-mode "${String(ctx.reviewMode).replace(/"/g, "'")}"`)
    if (ctx.reviewNote) cmdParts.push(`--review-note "${String(ctx.reviewNote).replace(/"/g, "'")}"`)
    if (ctx.modelingModel) cmdParts.push(`--modeling-model "${String(ctx.modelingModel).replace(/"/g, "'")}"`)
    if (ctx.reviewerModel) cmdParts.push(`--reviewer-model "${String(ctx.reviewerModel).replace(/"/g, "'")}"`)
    reviewWriteStep = `先将本轮独立审查结论原样写入 ${tmpReviewJsonPath}（若已存在则覆盖为以下 JSON，保留全部 must_fix）：\n\`\`\`json\n${JSON.stringify(ctx.reviewResult)}\n\`\`\``
  }

  const prompt = [
    `为 ${T} 补写降级终态账本（不修改模型文件）。`,
    runIdStep,
    ...(reviewWriteStep ? [reviewWriteStep] : []),
    `在 Bash 执行：\`${cmdParts.join(' ')}\`（若上面刚读出非空 run_id 请补上 --run-id <runId>）。`,
    `确认以下两个文件已生成且非空：${ledgerPath} 与 ${remPath}。`,
    `返回的 files 数组只列这两个文件：["${ledgerPath}", "${remPath}"]（不要把未生成的阶段报告放进 files），并回传 final_status、model_sha256 与 run_id。`,
  ].join('\n')

  const res = await _mSafeAgent(prompt, {
    agentType: 'general-purpose',
    label: '写入降级账本',
    phase: phaseTitle,
    schema: _MODEL_LEDGER_SCHEMA,
  })

  if (!res || typeof res !== 'object') {
    return {
      ok: false,
      final_status: 'failed_unusable',
      ledger_path: null,
      remaining_issues_path: null,
      model_sha256: null,
      run_id: runId,
      failed_stages: failedStages,
      artifacts: [],
    }
  }

  const ledgerOk = _mHasPath(res.files, ledgerPath, W, serverRun.workspaceRoot)
  const remOk = _mHasPath(res.files, remPath, W, serverRun.workspaceRoot)
  const confirmed = []
  if (ledgerOk) confirmed.push(ledgerPath)
  if (remOk) confirmed.push(remPath)
  const reportedRunId = res.run_id && String(res.run_id).trim() ? String(res.run_id).trim() : null
  // 服务端/已绑定 run_id 固定不变，绝不用子任务回传值覆盖
  const effectiveRunId = runId || reportedRunId
  const expectedModelSha = _mValidSha(ctx.expectedModelSha)
  const reportedModelSha = _mValidSha(res.model_sha256)

  if (!ledgerOk || !remOk || res.final_status === 'failed_unusable') {
    return {
      ok: false,
      final_status: 'failed_unusable',
      ledger_path: ledgerOk ? ledgerPath : null,
      remaining_issues_path: remOk ? remPath : null,
      model_sha256: reportedModelSha || expectedModelSha,
      run_id: effectiveRunId,
      failed_stages: failedStages,
      artifacts: confirmed,
      reason: '降级账本与未决清单未确认落盘',
    }
  }

  const ledgerCheck = await _mVerifyTerminalLedgerOnDisk({
    workspaceDir: W,
    workspaceRoot: serverRun.workspaceRoot,
    ledgerPath,
    candidatePath,
    expectedModelSha,
    expectedRunId: runId,
    expectedStatus: res.final_status || 'delivered_with_open_issues',
    remPath,
    reportedRunId,
    reportedModelSha,
  })
  if (!ledgerCheck.ok) {
    return {
      ok: false,
      final_status: 'failed_unusable',
      ledger_path: ledgerPath,
      remaining_issues_path: remPath,
      model_sha256: ledgerCheck.model_sha256 || expectedModelSha,
      run_id: runId || ledgerCheck.run_id || null,
      failed_stages: failedStages,
      artifacts: confirmed,
      reason: ledgerCheck.reason,
    }
  }

  const actualFailedStages = Array.isArray(ledgerCheck.failed_stages)
    ? ledgerCheck.failed_stages.slice()
    : (Array.isArray(res.failed_stages)
        ? res.failed_stages.filter((s) => typeof s === 'string' && s.trim())
        : failedStages.slice())

  return {
    ok: true,
    final_status: ledgerCheck.final_status || res.final_status || 'delivered_with_open_issues',
    ledger_path: ledgerPath,
    remaining_issues_path: remPath,
    model_sha256: ledgerCheck.model_sha256 || reportedModelSha || expectedModelSha,
    run_id: runId || ledgerCheck.run_id || null,
    failed_stages: actualFailedStages,
    artifacts: confirmed,
    reason: null,
  }
}

async function runModelingPipeline(ctx) {
  const W = ctx.workspaceDir || '.'
  const T = String(ctx.ticker || '').trim().toUpperCase()
  const C = ctx.company || T
  const R = ctx.researchDir
  const progressPath = ctx.progressPath || `${R}/.progress.json`
  const wfName = ctx.workflow || 'company-model'
  const emitPhases = ctx.emitPhases !== false
  const modeReq = ctx.mode || 'auto'
  const startModelPath = ctx.modelPath || null
  const expectedBaseSha = ctx.expectedBaselineSha256 || null
  const consensusThresholds = ctx.consensusThresholds || null
  const modelSpecPath = ctx.modelSpecPath || null
  const deepNotes = Boolean(ctx.deepNotes)
  const extraCtx = ctx.contextNote ? `${ctx.contextNote}\n` : ''

  const emptyIssues = () => ({
    actionable: [],
    baseline_legacy: [],
    missing_evidence: [],
    not_applicable: [],
  })

  if (ctx.skipIfNoModel && !startModelPath) {
    return {
      ok: true,
      status: 'skipped_no_model',
      candidate_path: null,
      model_sha256: null,
      baseline_path: null,
      baseline_sha256: null,
      consensus_path: null,
      fix_rounds: 0,
      failed_stages: [],
      artifacts: [],
      actionable_issues: [],
      open_issues_by_class: emptyIssues(),
      missing_required_sheets: [],
      remaining_issues_path: null,
      summary_10lines: '本次未传入起点模型，跳过模型更新。',
      run_id: null,
      actuals: _mEmptyActuals('未传入起点模型'),
      failure_reason: null,
    }
  }

  const setPhase = (title) => {
    if (emitPhases) phase(title)
    return emitPhases ? title : (ctx.phaseLabel || title)
  }

  const serverRun = _mServerBoundRunContext(ctx)
  let reviewerMeta = _mServerModelReviewerMeta(ctx)
  const enabledStages = _mEnabledStages(ctx)
  const auditEnabled = enabledStages.includes('audit')
  const reviewEnabled = enabledStages.includes('review')
  const dumpDir = `${R}/model_dump`
  const fpPath = `${dumpDir}/${T}-fingerprint.json`
  const coordMapPath = `${dumpDir}/coord_map.json`
  const transitionReceiptPath = `${dumpDir}/consensus-snapshot-receipt.json`
  const ledgerPath = `${dumpDir}/model-verification.json`
  const checkMdPath = `${dumpDir}/model-check.md`
  const reviewPackPath = `${dumpDir}/model-review-pack.md`
  const auditJsonPath = `${dumpDir}/model-audit.json`
  const auditMdPath = `${dumpDir}/model-audit.md`
  const consensusMdPath = `${dumpDir}/consensus-diff.md`
  const consensusJsonPath = `${dumpDir}/consensus-diff.json`
  const actualsPlanDefaultPath = `${dumpDir}/actuals_plan.json`
  const actualsMapReportPath = `${dumpDir}/actuals-mapping-report.md`
  const actualsFillReportPath = `${dumpDir}/actuals-fill-report.md`
  const prefillModelPath = `${dumpDir}/actuals_prefill.xlsx`
  const prefillCoordMapPath = `${dumpDir}/actuals_prefill_coord_map.json`
  const remPath = `${dumpDir}/remaining-issues.md`
  const mappingPath = `${R}/mapping.md`
  const modelDeltaPath = `${R}/model-delta.md`

  const failUnusable = (reason, failedStages, extra = {}) => ({
    ok: false,
    status: 'failed_unusable',
    candidate_path: extra.candidate_path || null,
    model_sha256: extra.model_sha256 || null,
    baseline_path: extra.baseline_path || startModelPath,
    baseline_sha256: extra.baseline_sha256 || null,
    consensus_path: extra.consensus_path || null,
    fix_rounds: extra.fix_rounds || 0,
    failed_stages: failedStages,
    artifacts: extra.artifacts || [],
    actionable_issues: extra.actionable_issues || [],
    open_issues_by_class: extra.open_issues_by_class || emptyIssues(),
    missing_required_sheets: extra.missing_required_sheets || [],
    remaining_issues_path: extra.remaining_issues_path || null,
    summary_10lines: reason,
    run_id: extra.run_id || null,
    actuals: extra.actuals || _mEmptyActuals(reason),
    failure_reason: reason,
    failure_category: extra.failure_category || _mClassifyError(null, reason),
  })

  // -------------------------------------------------------------------------
  // 阶段 1a：建模必需准备（核对起点模型与哈希、提取指纹、拉取财报材料与一致预期快照）
  // -------------------------------------------------------------------------
  const p1 = setPhase('建模准备')
  const auditFilingHint = auditEnabled
    ? '（优先复用工具已保存的原文路径并写入 filing_paths；获取 6-K EX-99.1 或业绩公告原文且未自动落盘时，存入 data/filings/ 并写入 filing_paths）'
    : ''
  const prepPrompt = [
    `${extraCtx}先读 .agents/skills/dalton-conventions/SKILL.md 与 .agents/skills/dalton-model/SKILL.md${modelSpecPath ? ` 及 ${modelSpecPath}` : ''}。`,
    `为 ${C}（${T}）执行建模准备（模式：${modeReq}${ctx.asOf ? `，基准日：${ctx.asOf}` : ''}${ctx.quarter ? `，财季：${ctx.quarter}` : ''}）：`,
    `1) 确定起点模型：${startModelPath ? `起点路径为 ${startModelPath}` : '按 dalton-model 第 1 步查找用户指定/上传模型或 data/models.json 已登记模型；均无模型时走新建（mode="build"），默认格式模板在 .agents/skills/dalton-model/assets/default_model_template.xlsx'}。${expectedBaseSha ? `若存在起点模型，先核对其 SHA-256 严格等于 ${expectedBaseSha}，不符时在 summary 说明并中止。` : ''}`,
    `2) 有起点模型（mode="update"）时，只读运行 \`python3 .agents/skills/dalton-model/scripts/model_fingerprint.py <起点模型> --ticker "${T}" --out "${fpPath}"\` 提取基线指纹，并检查起点健康度（若预测期已全为硬编码常数或冻结窗格严重错位，在 baseline_health_warning 写明）。新建模型（mode="build"）时对默认模板提取指纹至 "${fpPath}"。随后运行 \`python3 .agents/skills/dalton-model/scripts/model_edit.py next-path --workspace-dir "${W}" --ticker "${T}"\`（有起点模型时补 \`--baseline "<起点模型>"\`）计算本轮输出路径填入 planned_output_path。`,
    `3) 收集一手财报材料与指引记录${auditFilingHint}，并获取市场一致预期快照：${_mConsensusSourceHint()}`,
    deepNotes
      ? `4) 将财报披露行项与原模型行项的对应关系写入 ${mappingPath}（至少 50 字节），并在 files 中返回 ${mappingPath}。`
      : `4) 机器产物写入 ${dumpDir}/（免语言审查目录）。`,
    `返回 JSON：files、summary、mode（build 或 update）、baseline_path、baseline_sha256、fingerprint_path、consensus_path（指上述 *_items.json 比对文件）、planned_output_path、baseline_health_warning、extract_single（起点是多公司整本、本轮另存为单家模型时填 true，否则 false）${auditEnabled ? '、filing_paths' : ''}。`,
  ].join('\n')

  const prep = await _mSafeAgent(prepPrompt, {
    agentType: 'general-purpose',
    label: '建模准备',
    phase: p1,
    schema: _MODEL_PREP_SCHEMA,
  })
  if (!prep) {
    const prepErr = _mGetLastError('建模准备')
    const prepCat = prepErr ? prepErr.category : 'other'
    const prepDetail = prepErr && prepErr.error ? `（${_mClipErrorDetail(prepErr.error)}）` : ''
    const prepReason =
      prepCat === 'quota_exhausted'
        ? `建模准备阶段因模型额度耗尽失败${prepDetail}，未产出基线指纹与准备材料`
        : prepCat === 'timeout'
          ? `建模准备阶段超时${prepDetail}，未产出基线指纹与准备材料`
          : `建模准备阶段失败${prepDetail}，未产出基线指纹与准备材料`
    return failUnusable(prepReason, ['prepare'], { failure_category: prepCat })
  }

  const effMode = prep.mode === 'build' ? 'build' : 'update'
  const baselinePath = _mNormPath(prep.baseline_path || startModelPath, W)
  const baselineSha = _mValidSha(prep.baseline_sha256)
  const fingerprintPath = _mNormPath(prep.fingerprint_path || fpPath, W) || fpPath
  const consensusPath = _mNormPath(prep.consensus_path, W)
  const extractSingle = prep.extract_single === true
  const filingPaths = _mCollectFilingPaths(ctx, prep, W)
  let plannedCandPath = _mValidModelOutPath(prep.planned_output_path, baselinePath, W)
  const artifacts = []
  const failedStages = []
  if (deepNotes) {
    if (_mHasPath(prep.files, mappingPath, W)) {
      _mPushUnique(artifacts, mappingPath)
    } else {
      _mPushUnique(failedStages, 'mapping')
    }
  }

  // -------------------------------------------------------------------------
  // 阶段 1b（可选、独立失败边界）：新披露期间实际值自动填充准备
  // 仅在 update 模式且存在起点模型时尝试；超时、报错或无披露文件只记录 actuals.used=false，
  // 绝不影响必需准备产物，也不记入 failedStages，照常进入阶段 2a。
  // -------------------------------------------------------------------------
  let actualsPlanPath = null
  let actualsReportPath = null
  let actualsPeriods = []
  let actualsPrepMeta = null
  let actualsInfo = _mEmptyActuals(
    effMode === 'build' ? '新建模型先搭建结构，未在准备阶段生成预填计划' : '未生成自动填充计划'
  )
  if (effMode === 'update' && baselinePath) {
    const actualsPrepPrompt = [
      `${extraCtx}为 ${C}（${T}）执行可选的新披露期间实际值自动填充准备（起点模型：${baselinePath}，基线指纹：${fingerprintPath}${ctx.quarter ? `，目标财季：${ctx.quarter}` : ''}；全部命令仅读取模型或写中间文件，保持起点模型只读）。`,
      `本步骤仅作辅助：缺少目标期间披露文件、任一步报错、映射尚无已确认行或用户指定手工时，直接将 actuals_plan_path 设为 null、在 actuals_skipped_reason 写明原因并正常返回，以继续后续建模。`,
      `1) 披露取数：${_mActualsSourceHint()}`,
      `2) 依次运行三条纯本地命令：`,
      `   a) \`python3 .agents/skills/dalton-model/scripts/model_actuals_autofill.py snapshot --workspace-dir "${W}" --ticker "${T}" --period "<期间>" --input-dir "data/filings/${T}/<期间>"\`（生成披露快照到 data/actuals/${T}/<期间>.snapshot.json；若原文不在该目录，可用 --table <保留表格结构的Markdown或HTML文件> 显式传入）；`,
      `   b) \`python3 .agents/skills/dalton-model/scripts/model_actuals_autofill.py map --workspace-dir "${W}" --ticker "${T}" --model "${baselinePath}" --fingerprint "${fingerprintPath}" --snapshots "data/actuals/${T}/" --report "${actualsMapReportPath}"\`（生成或复核行项映射 data/actuals/${T}/mapping.json；读过财报后能确定的待定行，可在该文件中将 status 改为 confirmed 并写一句依据，拿不准的保持原状）；`,
      `   c) \`python3 .agents/skills/dalton-model/scripts/model_actuals_autofill.py plan --workspace-dir "${W}" --ticker "${T}" --model "${baselinePath}" --fingerprint "${fingerprintPath}" --periods "<期间>" --out "${actualsPlanDefaultPath}" --report "${actualsFillReportPath}"\`（只读生成预填计划与填充报告）。`,
      `3) 若 plan 产出有效预填计划（skipped 为 false 且 plan_path 非空），按 plan 输出的 JSON 原样填入：actuals_plan_path（取 plan_path）、actuals_report_path（取 report_path）、actuals_periods（取 periods 字符串数组）、actuals_period_end（取 period_end，缺失填 null）、actuals_filled_cells（取 filled_cells）、actuals_derived_cells（取 derived_cells）、actuals_pending_rows（取 pending_items）；否则 actuals_plan_path 填 null，actuals_skipped_reason 写明原因，summary 写一句「本轮未使用自动填充：<原因>」。`,
      `返回 JSON：files（可选）、summary、actuals_plan_path、actuals_report_path、actuals_periods、actuals_period_end、actuals_filled_cells、actuals_derived_cells、actuals_pending_rows、actuals_skipped_reason。`,
    ].join('\n')

    const actualsPrep = await _mSafeAgent(actualsPrepPrompt, {
      agentType: 'general-purpose',
      label: '实际值自动填充准备',
      phase: p1,
      schema: _MODEL_ACTUALS_PREP_SCHEMA,
      checkFiles: false,
    })
    if (!actualsPrep) {
      const apErr = _mGetLastError('实际值自动填充准备')
      const apCat = apErr ? apErr.category : 'other'
      const apReason =
        apCat === 'timeout'
          ? '实际值自动填充准备超时，已跳过并改走手工路径'
          : apCat === 'quota_exhausted'
            ? '实际值自动填充准备因额度受限跳过，已改走手工路径'
            : '实际值自动填充准备未产出计划，已改走手工路径'
      log(`[modeling] ${apReason}`)
      actualsInfo = _mEmptyActuals(apReason)
    } else {
      const candPlan = _mNormPath(actualsPrep.actuals_plan_path, W)
      const candReport = _mNormPath(actualsPrep.actuals_report_path, W)
      const skipReason =
        typeof actualsPrep.actuals_skipped_reason === 'string' && actualsPrep.actuals_skipped_reason.trim()
          ? actualsPrep.actuals_skipped_reason.trim()
          : null
      if (candPlan) {
        actualsPlanPath = candPlan
        actualsReportPath = candReport || actualsFillReportPath
        actualsPeriods = Array.isArray(actualsPrep.actuals_periods)
          ? actualsPrep.actuals_periods.map((p) => String(p || '').trim()).filter(Boolean)
          : []
        actualsPrepMeta = {
          period: actualsPeriods.length ? actualsPeriods[actualsPeriods.length - 1] : null,
          period_end:
            typeof actualsPrep.actuals_period_end === 'string' && actualsPrep.actuals_period_end.trim()
              ? actualsPrep.actuals_period_end.trim()
              : null,
          filled_cells: typeof actualsPrep.actuals_filled_cells === 'number' ? actualsPrep.actuals_filled_cells : null,
          derived_cells: typeof actualsPrep.actuals_derived_cells === 'number' ? actualsPrep.actuals_derived_cells : null,
          pending_rows: typeof actualsPrep.actuals_pending_rows === 'number' ? actualsPrep.actuals_pending_rows : null,
          report_path: actualsReportPath,
        }
        actualsInfo = _mEmptyActuals('预填计划尚未确认写入最终候选')
      } else {
        actualsInfo = _mEmptyActuals(skipReason || '准备阶段未生成自动填充计划')
      }
    }
  }

  // 优先直接使用服务端绑定的 run_id（不从共享 .progress.json 读取）；仅无服务端绑定时回退读取
  let runId = serverRun.runId || (ctx.runId && String(ctx.runId).trim()) || null
  if (!runId) {
    runId = await _mReadLiveRunId(progressPath, p1)
  }

  // -------------------------------------------------------------------------
  // 阶段 2a：先绑定本轮输出路径，再受控原地建模并确认可读候选模型落盘
  // （没有拿到合法 next_path 绝不派发编辑；避免省略 --out 后超时丢失已发布候选）
  // -------------------------------------------------------------------------
  const p2 = setPhase('建模与一致预期对照')
  if (!plannedCandPath) {
    const resolvedCand = await _mResolveNextModelPath(
      W,
      T,
      baselinePath,
      `${dumpDir}/planned-output.json`,
      p2,
      '绑定输出路径'
    )
    plannedCandPath = _mValidModelOutPath(resolvedCand, baselinePath, W)
  }
  if (!plannedCandPath) {
    return failUnusable('本轮模型输出路径绑定失败（未获得合法 next_path），未派发模型构建与落盘', [...failedStages, 'model'], {
      baseline_path: baselinePath,
      baseline_sha256: baselineSha,
      consensus_path: consensusPath,
      artifacts,
      run_id: runId,
    })
  }
  let candidatePath = null
  try {
  const thresholdArg = consensusThresholds
    ? ` --thresholds '${typeof consensusThresholds === 'string' ? consensusThresholds : JSON.stringify(consensusThresholds)}'`
    : ''
  const editSourcePath = baselinePath || '.agents/skills/dalton-model/assets/default_model_template.xlsx'
  const stage2aOutArg = ` --out "${plannedCandPath}"`
  const editRunIdArg = serverRun.runId
    ? ` --run-id "${serverRun.runId}"`
    : (progressPath ? ` --progress-path "${progressPath}"` : '')
  const prefillFpPath = `${dumpDir}/${T}-prefill-fingerprint.json`
  const buildStage2aPrompt = (withPrefill) => {
    const editStepLines = withPrefill
      ? [
          `- 准备阶段已生成实际值预填计划 ${actualsPlanPath}${actualsReportPath ? `（填充报告见 ${actualsReportPath}）` : ''}，按「先生成预填稿、再增量落盘最终候选」两步执行（预填稿仅作中间文件，保留 model/ 版本号与发布回执给最终候选）：`,
          `  1) 将预填计划应用到中间路径 ${prefillModelPath}（加 --staging --skip-recalc，保持原 <calcPr>）：\`python3 .agents/skills/dalton-model/scripts/model_edit.py apply --baseline "${editSourcePath}" --ticker "${T}" --plan "${actualsPlanPath}" --out "${prefillModelPath}" --workspace-dir "${W}" --fingerprint "${fingerprintPath}" --coord-map-out "${prefillCoordMapPath}" --mode "${effMode}"${expectedBaseSha ? ` --expected-baseline-sha256 "${expectedBaseSha}"` : ''} --staging --skip-recalc\`；`,
          `  2) 对预填稿 ${prefillModelPath} 提取指纹：\`python3 .agents/skills/dalton-model/scripts/model_fingerprint.py "${prefillModelPath}" --ticker "${T}" --out "${prefillFpPath}"\`；再以预填稿为 --baseline、合并 ${prefillCoordMapPath}，将完整建模编辑计划（补齐填充报告待定清单行项、转实际值列驱动假设改反算公式、扩展预测期并调整预测；省略 --skip-recalc 以触发复算）落盘到本轮绑定输出路径 ${plannedCandPath}：\`python3 .agents/skills/dalton-model/scripts/model_edit.py apply --baseline "${prefillModelPath}" --ticker "${T}" --plan "<edit_plan.json>"${stage2aOutArg} --workspace-dir "${W}" --fingerprint "${prefillFpPath}" --prior-coord-map "${prefillCoordMapPath}" --coord-map-out "${coordMapPath}" --mode "${effMode}"${editRunIdArg}\`。落盘复算完成后直接返回 JSON（填 actuals_applied=true、actuals_skipped_reason=null；合计行核对与待定格同步由流水线在交付前统一执行）；`,
          `  3) 若预填应用失败，跳过预填，改按常规手工路径从起点模型 ${editSourcePath} 一次落盘至 ${plannedCandPath}（省略 --prior-coord-map），在返回 JSON 中填 actuals_applied=false 与 actuals_skipped_reason 并正常返回。`,
        ]
      : [
          `- 准备编辑计划 JSON，统一经由 \`python3 .agents/skills/dalton-model/scripts/model_edit.py apply --baseline "${editSourcePath}" --ticker "${T}" --plan "<edit_plan.json>"${stage2aOutArg} --workspace-dir "${W}" --fingerprint "${fingerprintPath}" --coord-map-out "${coordMapPath}" --mode "${effMode}"${editRunIdArg}${expectedBaseSha ? ` --expected-baseline-sha256 "${expectedBaseSha}"` : ''}\` 执行受控原地编辑、落盘前母本缓存恢复、落盘后可读性确认与 LibreOffice 临时副本复算写回。`,
        ]
    return [
      `${extraCtx}先读 .agents/skills/dalton-model/SKILL.md、.agents/skills/dalton-model/references/forecast-rules.md、.agents/skills/dalton-model/references/rollforward.md 与 .agents/skills/dalton-model/references/format-spec.md${modelSpecPath ? `，以及 ${modelSpecPath}` : ''}。`,
      `目标公司：${C}（${T}）；模式：${effMode}；起点模型：${editSourcePath}；基线指纹：${fingerprintPath}；本轮绑定输出路径：${plannedCandPath}。`,
      `执行独立建模与受控原地编辑（先落盘并确认可读候选模型，暂不写一致预期快照）：`,
      `- 完整遵守既有建模约定：预测期金额全部用公式算出、由季度汇总的年度列按行项类型写公式、季度预测覆盖至下一财年 Q4、年度预测覆盖至少 3 个完整财年（下一财年各季度加之后两个完整财年），原模型保持只读；多公司行业整本只改 ${T} 所属工作表与变更记录，保留其他公司工作表原状。`,
      ...editStepLines,
      `返回 JSON：files（含落盘后的候选模型路径与 ${coordMapPath}）、summary、candidate_path、model_sha256（64 位）、recalc_status${withPrefill ? '、actuals_applied、actuals_skipped_reason' : ''}。`,
    ].join('\n')
  }

  let stage2aLabel = '模型构建与落盘'
  let stage2a = await _mSafeAgent(buildStage2aPrompt(Boolean(actualsPlanPath)), {
    agentType: 'general-purpose',
    label: stage2aLabel,
    phase: p2,
    schema: _MODEL_STAGE2A_SCHEMA,
  })
  candidatePath = null
  let modelSha = null
  let verifiedPair = null
  // 无论子任务是否回传成功，更新 candidatePath 之前一律按预绑路径与本轮 run_id（或经日志复用的续跑链）确定性核验盘上可读性、哈希与发布回执；
  // 预填稿写在中间路径 model_dump/actuals_prefill.xlsx，不写发布回执，绝不会被误采纳为最终候选。
  let stage2aErr = !stage2a ? _mGetLastError(stage2aLabel) : null
  let diskProbe = await _mProbeCandidateOnDisk(
    plannedCandPath,
    W,
    p2,
    '核验候选落盘',
    runId,
    true,
    progressPath,
    stage2aLabel,
    serverRun.runDir,
    serverRun.resumedFrom,
    transitionReceiptPath,
    coordMapPath
  )
  let fellBackToManualStage2a = false
  let stage2aActualsSkipReason = null
  if (
    actualsPlanPath &&
    !(diskProbe.verified && diskProbe.readable && diskProbe.model_sha256 && diskProbe.run_matched) &&
    diskProbe.verified &&
    !diskProbe.exists
  ) {
    // 预填阶段2a超时或中途失败且未在最终候选路径落盘：不采纳中间预填稿，改按常规手工路径从起点原模型重新建模。
    const prefillFailCat = stage2aErr ? stage2aErr.category : 'other'
    const prefillFailReason =
      prefillFailCat === 'timeout'
        ? '预填建模子任务超时且未产出最终候选，已回退手工路径'
        : '预填建模未产出最终候选，已回退手工路径'
    log(`[modeling] ${prefillFailReason}，改从起点原模型 ${editSourcePath} 直接落盘至 ${plannedCandPath}`)
    fellBackToManualStage2a = true
    actualsInfo = _mEmptyActuals(prefillFailReason)
    stage2aLabel = '模型构建与落盘（手工回退）'
    stage2a = await _mSafeAgent(buildStage2aPrompt(false), {
      agentType: 'general-purpose',
      label: stage2aLabel,
      phase: p2,
      schema: _MODEL_STAGE2A_SCHEMA,
    })
    stage2aErr = !stage2a ? _mGetLastError(stage2aLabel) : null
    diskProbe = await _mProbeCandidateOnDisk(
      plannedCandPath,
      W,
      p2,
      '核验候选落盘',
      runId,
      true,
      progressPath,
      stage2aLabel,
      serverRun.runDir,
      serverRun.resumedFrom,
      transitionReceiptPath,
      coordMapPath
    )
  }
  const effectiveStage2aErr = stage2aErr || (diskProbe && diskProbe.dispatch_error) || null
  if (diskProbe.verified && diskProbe.readable && diskProbe.model_sha256 && diskProbe.run_matched) {
    candidatePath = plannedCandPath
    modelSha = diskProbe.model_sha256
    verifiedPair = {
      model_sha256: diskProbe.model_sha256,
      coord_map_sha256: diskProbe.coord_map_sha256 || null,
      receipt_run_id: diskProbe.receipt_run_id || null,
    }
    if (!stage2a || stage2a.recalc_status === 'recalc_failed') {
      _mPushUnique(failedStages, 'recalc')
    }
    if (!stage2a) {
      const errTag = effectiveStage2aErr ? _mErrorCategoryLabel(effectiveStage2aErr.category) : '未回传'
      log(`[modeling] 模型构建子任务${errTag}，但已绑定候选 ${candidatePath} 已由本轮落盘且回执与哈希核验通过，按 recalc 降级继续后续阶段`)
    }
    if (
      actualsPlanPath &&
      !fellBackToManualStage2a &&
      stage2a &&
      stage2a.actuals_applied === false &&
      typeof stage2a.actuals_skipped_reason === 'string' &&
      stage2a.actuals_skipped_reason.trim()
    ) {
      stage2aActualsSkipReason = stage2a.actuals_skipped_reason.trim()
    }
  }
  if (!candidatePath) {
    let failCategory = 'other'
    let failReason = ''
    if (!diskProbe.verified) {
      if (!runId) {
        failCategory = effectiveStage2aErr ? effectiveStage2aErr.category : 'other'
        failReason = '缺少本轮 run_id，模型构建与落盘阶段候选按未核验处理，不采纳候选模型'
      } else {
        const probeCat = diskProbe.error_category || (effectiveStage2aErr && effectiveStage2aErr.category) || 'other'
        failCategory = probeCat
        const detail = _mClipErrorDetail(diskProbe.error || (effectiveStage2aErr && effectiveStage2aErr.error) || '')
        const detailSuffix = detail ? `：${detail}` : ''
        if (probeCat === 'quota_exhausted') {
          failReason = `模型构建与落盘阶段候选核验因模型额度耗尽失败（未核验${detailSuffix}），不采纳候选模型`
        } else if (probeCat === 'timeout') {
          failReason = `模型构建与落盘阶段候选核验超时（未核验${detailSuffix}），不采纳候选模型`
        } else {
          failReason = `模型构建与落盘阶段候选核验失败（未核验${detailSuffix}），不采纳候选模型`
        }
      }
    } else if (diskProbe.exists && !diskProbe.run_matched) {
      failCategory = effectiveStage2aErr ? effectiveStage2aErr.category : 'other'
      failReason = '模型构建与落盘阶段预绑路径文件发布回执不匹配本轮 run_id，不采纳候选模型'
    } else {
      failCategory = effectiveStage2aErr ? effectiveStage2aErr.category : 'other'
      const detail = _mClipErrorDetail((effectiveStage2aErr && effectiveStage2aErr.error) || '')
      const detailSuffix = detail ? `（${detail}）` : ''
      if (failCategory === 'quota_exhausted') {
        failReason = `模型构建与落盘阶段因模型额度耗尽中断且未产出可读候选模型${detailSuffix}`
      } else if (failCategory === 'timeout') {
        failReason = `模型构建与落盘阶段超时且未产出可读候选模型${detailSuffix}`
      } else {
        failReason = `模型构建与落盘阶段未产出可读候选模型${detailSuffix}`
      }
    }
    return failUnusable(failReason, [...failedStages, 'model'], {
      baseline_path: baselinePath,
      baseline_sha256: baselineSha,
      consensus_path: consensusPath,
      artifacts,
      run_id: runId,
      failure_category: failCategory,
    })
  }

  // -------------------------------------------------------------------------
  // 阶段 2b：一致预期快照隔离与差异对照（超时或返空时候选已落盘，记 consensus 降级并继续交付）
  // -------------------------------------------------------------------------
  const consReworkFpPath = `${dumpDir}/${T}-consensus-rework-fingerprint.json`
  // 更新模式：上一版对刚披露季度的预测对新填实际值（模型预测对账，只写 model_dump，结果不影响交付）
  const forecastCheckStep =
    effMode === 'update' && baselinePath
      ? `4) 模型预测对账：运行 \`python3 .agents/skills/dalton-model/scripts/model_forecast_check.py check --workspace-dir "${W}" --baseline "${baselinePath}" --model "${candidatePath}"${ctx.quarter ? ` --period "${ctx.quarter}"` : ''} --research-dir "${R}"\`，生成 ${dumpDir}/forecast-vs-actual.json 与 .md；返回 skipped（无上一版登记、无本轮实际值记录或无可比单元格）时照常继续。`
      : null
  const stage2bPrompt = [
    `${extraCtx}先读 .agents/skills/dalton-model/references/sanity-check.md。`,
    `对已落盘的 ${C}（${T}）候选模型 ${candidatePath}${modelSha ? `（sha256：${modelSha}）` : ''} 执行一致预期快照写入与差异对照：`,
    `1) 用 \`python3 .agents/skills/dalton-model/scripts/model_consensus.py write-snapshot --model "${candidatePath}" --ticker "${T}" --consensus "${consensusPath || 'data/consensus/<最新文件>_items.json'}" --coord-map "${coordMapPath}"${editRunIdArg}\` 把外部参考值写入独立快照区（不把一致预期硬编码为本方预测或结果公式依赖）。`,
    `2) 运行 \`python3 .agents/skills/dalton-model/scripts/model_consensus.py diff --model "${candidatePath}" --ticker "${T}" --research-dir "${R}"${consensusPath ? ` --consensus "${consensusPath}"` : ''}${thresholdArg}\` 生成 ${consensusMdPath} 与 ${consensusJsonPath}。`,
    `3) 若核心指标超阈值（营业总收入 ±5%、利润与稀释 EPS ±10%、近盈亏平衡 ±150bp），拆到分部与驱动假设做一次返工复核：自身假设遗漏或口径有误时，先对当前候选重提指纹（\`python3 .agents/skills/dalton-model/scripts/model_fingerprint.py "${candidatePath}" --ticker "${T}" --out "${consReworkFpPath}"\`）并取当前候选 64 位 SHA-256，再用 \`python3 .agents/skills/dalton-model/scripts/model_edit.py apply --baseline "${candidatePath}" --ticker "${T}" --plan "<consensus_rework_plan.json>" --out "${candidatePath}" --in-place --workspace-dir "${W}" --fingerprint "${consReworkFpPath}" --prior-coord-map "${coordMapPath}" --coord-map-out "${coordMapPath}" --expected-baseline-sha256 "<当前候选64位SHA-256>" --mode "${effMode}"${editRunIdArg}\` 只改驱动假设并合并坐标映射，随后按最新模型哈希重跑 \`python3 .agents/skills/dalton-model/scripts/model_consensus.py diff --model "${candidatePath}" --ticker "${T}" --research-dir "${R}"${consensusPath ? ` --consensus "${consensusPath}"` : ''}${thresholdArg}\` 刷新 ${consensusMdPath} 与 ${consensusJsonPath}；有可核实独立依据则保留并在对照表与变更记录写明一句具体理由。`,
    forecastCheckStep,
    `返回 JSON：files（含 ${candidatePath}、${coordMapPath}、${consensusMdPath} 与 ${consensusJsonPath}）、summary、candidate_path、model_sha256（64 位）、recalc_status、consensus_status、consensus_diff_generated。`,
  ].filter(Boolean).join('\n')

  const stage2b = await _mSafeAgent(stage2bPrompt, {
    agentType: 'general-purpose',
    label: '一致预期对照',
    phase: p2,
    schema: _MODEL_STAGE2B_SCHEMA,
  })
  // 无论阶段 2b 正常返回还是超时/返空，都必须重新确定性核验已绑定候选的工作簿、coord_map 与回执：
  // 防止原地写入后超时或半途改写导致工作流返回旧哈希、账本却记录盘上新文件哈希。
  const s2bProbe = await _mProbeCandidateOnDisk(
    candidatePath,
    W,
    p2,
    '核验候选落盘',
    runId,
    true,
    progressPath,
    '模型构建与落盘',
    serverRun.runDir,
    serverRun.resumedFrom,
    transitionReceiptPath,
    coordMapPath
  )
  if (s2bProbe.verified && s2bProbe.readable && s2bProbe.model_sha256 && s2bProbe.run_matched) {
    modelSha = s2bProbe.model_sha256
    verifiedPair = {
      model_sha256: s2bProbe.model_sha256,
      coord_map_sha256: s2bProbe.coord_map_sha256 || null,
      receipt_run_id: s2bProbe.receipt_run_id || null,
    }
  } else {
    const s2bFailReason = !s2bProbe.verified
      ? '一致预期对照后已绑定候选核验失败（未核验），停止交付'
      : (!s2bProbe.readable
          ? '一致预期对照后已绑定候选模型不可读，无法交付'
          : '一致预期对照后已绑定候选工作簿、coord_map 或发布回执不一致，停止交付')
    return failUnusable(s2bFailReason, [...failedStages, 'consensus'], {
      baseline_path: baselinePath,
      baseline_sha256: baselineSha,
      consensus_path: consensusPath,
      artifacts,
      run_id: runId,
    })
  }
  if (!stage2b) {
    _mPushUnique(failedStages, 'consensus')
  } else {
    // 候选路径固定使用预先绑定的 candidatePath，绝不接受子任务自报路径或哈希替换；
    // 合法绝对路径（与绑定相对路径指向同一文件）正常接受，不误判降级。
    const s2bCand = _mNormPath(stage2b.candidate_path, W)
    const s2bPathMismatch = Boolean(s2bCand && !_mSameBoundPath(s2bCand, candidatePath, W))
    if (s2bPathMismatch) {
      log(`[modeling] 一致预期对照子任务自报路径 ${s2bCand} 与已绑定路径 ${candidatePath} 不一致，已忽略自报路径并按已绑定路径核验`)
      _mPushUnique(failedStages, 'consensus')
    }
    if (stage2b.recalc_status === 'recalc_failed') _mPushUnique(failedStages, 'recalc')
    const consMdOk = !s2bPathMismatch && _mHasPath(stage2b.files, consensusMdPath, W)
    const consJsonOk = !s2bPathMismatch && _mHasPath(stage2b.files, consensusJsonPath, W)
    if (stage2b.consensus_diff_generated === false || !consMdOk || !consJsonOk) {
      _mPushUnique(failedStages, 'consensus')
    }
    if (consMdOk) _mPushUnique(artifacts, consensusMdPath)
    if (consJsonOk) _mPushUnique(artifacts, consensusJsonPath)
  }

  // -------------------------------------------------------------------------
  // 阶段 3 & 阶段 6：本轮范围检查 + 仅「本轮可修」交回修改（最多两轮）
  // -------------------------------------------------------------------------
  let fixRounds = 0
  let finalStatus = 'delivered_with_open_issues'
  let actionableIssues = []
  let openByClass = emptyIssues()
  let missingRequiredSheets = []
  let remainingIssuesPath = null
  let summary10 = (stage2b && stage2b.summary) || (stage2a && stage2a.summary) || ''

  while (true) {
    const chkPhase = setPhase(fixRounds === 0 ? '模型本轮范围检查' : `模型本轮范围复查 ${fixRounds}`)
    const chkLabel = fixRounds === 0 ? '模型本轮范围检查' : `模型本轮范围复查 ${fixRounds}`

    const chkCmdParts = [
      `python3 .agents/skills/dalton-model/scripts/model_check.py check`,
      `--workspace "${W}"`,
      `--ticker "${T}"`,
      `--research-dir "${R}"`,
      `--candidate "${candidatePath}"`,
      `--workflow "${wfName}"`,
      `--mode "${effMode}"`,
      `--fix-round ${fixRounds}`,
      `--coord-map "${coordMapPath}"`,
    ]
    if (baselinePath) chkCmdParts.push(`--baseline "${baselinePath}"`)
    if (fingerprintPath) chkCmdParts.push(`--fingerprint "${fingerprintPath}"`)
    if (runId) chkCmdParts.push(`--run-id "${runId}"`)
    if (extractSingle && baselinePath) chkCmdParts.push('--extract-single')
    if (failedStages.length) chkCmdParts.push(`--failed-stages "${failedStages.join(',')}"`)
    chkCmdParts.push(`--enabled-stages "${enabledStages.join(',')}"`)

    const chkPrompt = [
      `对 ${T} 候选模型 ${candidatePath} 执行第 ${fixRounds} 轮本轮范围格式与结构检查（不修改模型文件）。`,
      `在 Bash 运行：\`${chkCmdParts.join(' ')}\`。`,
      `核对生成的 ${checkMdPath}、${reviewPackPath}、${ledgerPath}（以及存在剩余问题时的 ${remPath}）。`,
      `按脚本 JSON 输出返回：files、summary、readable、final_status、model_sha256、actionable_count、actionable_issues、baseline_legacy_issues、missing_evidence_issues、not_applicable_issues、missing_required_sheets、remaining_issues_path、summary_10lines。`,
    ].join('\n')

    const chk = await _mSafeAgent(chkPrompt, {
      agentType: 'general-purpose',
      label: chkLabel,
      phase: chkPhase,
      schema: _MODEL_CHECK_SCHEMA,
    })

    const chkLedgerOk = Boolean(chk && _mHasPath(chk.files, ledgerPath, W))
    const chkRemOk = Boolean(chk && _mHasPath(chk.files, remPath, W))
    const chkDeliverableConfirmed =
      Boolean(chk) &&
      chk.readable &&
      chk.final_status !== 'failed_unusable' &&
      chkLedgerOk &&
      (chk.final_status === 'pass' || chkRemOk)

    if (!chk || (chk.readable && chk.final_status !== 'failed_unusable' && !chkDeliverableConfirmed)) {
      _mPushUnique(failedStages, 'check')
      const fb = await writeFallbackLedger({
        workspaceDir: W,
        workspaceRoot: serverRun.workspaceRoot,
        ticker: T,
        researchDir: R,
        progressPath,
        workflow: wfName,
        mode: effMode,
        candidatePath,
        baselinePath,
        expectedModelSha: modelSha,
        kind: 'modeling',
        failedStages,
        enabledStages,
        runId,
        fixRounds,
        reason: `${chkLabel}超时或未确认账本落盘，已保留可读候选并降级写账本`,
        phaseLabel: chkPhase,
      })
      if (!runId && fb.run_id) runId = fb.run_id
      for (const a of fb.artifacts) _mPushUnique(artifacts, a)
      if (!fb.ok || fb.final_status === 'failed_unusable') {
        return failUnusable(fb.reason || '降级账本与未决清单未确认落盘，无法判定可交付', failedStages, {
          candidate_path: candidatePath,
          model_sha256: modelSha,
          baseline_path: baselinePath,
          baseline_sha256: baselineSha,
          consensus_path: consensusPath,
          fix_rounds: fixRounds,
          artifacts,
          run_id: runId,
        })
      }
      modelSha = fb.model_sha256 || modelSha
      if (Array.isArray(fb.failed_stages)) {
        const nextFs = []
        for (const fs of fb.failed_stages) {
          if (typeof fs === 'string' && fs.trim()) _mPushUnique(nextFs, fs.trim())
        }
        failedStages.splice(0, failedStages.length, ...nextFs)
      }
      finalStatus = fb.final_status
      remainingIssuesPath = fb.remaining_issues_path
      break
    }

    if (!chk.readable || chk.final_status === 'failed_unusable') {
      return failUnusable(chk.summary || '候选模型不可读，无法交付', [...failedStages, 'check'], {
        baseline_path: baselinePath,
        baseline_sha256: baselineSha,
        consensus_path: consensusPath,
        fix_rounds: fixRounds,
        artifacts,
        run_id: runId,
      })
    }

    const chkSha = _mValidSha(chk.model_sha256)
    if (modelSha && chkSha && chkSha !== modelSha) {
      return failUnusable(
        `模型检查子任务读取的哈希（${chkSha.slice(0, 12)}）与已核验候选哈希（${modelSha.slice(0, 12)}）不一致，停止交付`,
        [...failedStages, 'check'],
        {
          candidate_path: candidatePath,
          model_sha256: modelSha,
          baseline_path: baselinePath,
          baseline_sha256: baselineSha,
          consensus_path: consensusPath,
          fix_rounds: fixRounds,
          artifacts,
          run_id: runId,
        }
      )
    }
    const chkRunId = typeof chk.run_id === 'string' && chk.run_id.trim() ? chk.run_id.trim() : null
    if (runId && chkRunId && chkRunId !== runId) {
      return failUnusable(
        `模型检查子任务回传的 run_id（${chkRunId}）与服务端固定 run_id（${runId}）不一致，停止交付`,
        [...failedStages, 'check'],
        {
          candidate_path: candidatePath,
          model_sha256: modelSha,
          baseline_path: baselinePath,
          baseline_sha256: baselineSha,
          consensus_path: consensusPath,
          fix_rounds: fixRounds,
          artifacts,
          run_id: runId,
        }
      )
    }
    modelSha = modelSha || chkSha
    actionableIssues = Array.isArray(chk.actionable_issues) ? chk.actionable_issues : []
    openByClass = {
      actionable: actionableIssues,
      baseline_legacy: Array.isArray(chk.baseline_legacy_issues) ? chk.baseline_legacy_issues : [],
      missing_evidence: Array.isArray(chk.missing_evidence_issues) ? chk.missing_evidence_issues : [],
      not_applicable: Array.isArray(chk.not_applicable_issues) ? chk.not_applicable_issues : [],
    }
    missingRequiredSheets = Array.isArray(chk.missing_required_sheets) ? chk.missing_required_sheets : []
    summary10 = chk.summary_10lines || chk.summary || summary10
    if (chkLedgerOk) _mPushUnique(artifacts, ledgerPath)
    if (_mHasPath(chk.files, checkMdPath, W)) _mPushUnique(artifacts, checkMdPath)
    if (_mHasPath(chk.files, reviewPackPath, W)) _mPushUnique(artifacts, reviewPackPath)

    // -----------------------------------------------------------------------
    // P1 阶段 4（服务端数字核验）与阶段 5（零工具异族独立审查）：
    // 按服务端实际挂载的 check_model_numbers 与已编译的 dalton-model-reviewer 启用，
    // 缺哪个就不派哪个；P0 路径（无 P1 能力时）行为与 P0-b 完全一致。
    // -----------------------------------------------------------------------
    let mergedActionable = actionableIssues.slice()
    let auditFailedThisRound = false
    let reviewFailedThisRound = false
    let latestReviewRes = null
    let p1Upd = null
    let p1LedgerOk = true

    if (auditEnabled) {
      // 阶段 4：服务端数字核验（check_model_numbers，仅提示、不进入自动改模回路）
      const auditPhase = setPhase(fixRounds === 0 ? '模型历史数字核验' : `模型历史数字复核 ${fixRounds}`)
      const auditLabel = fixRounds === 0 ? '模型数字核验' : `模型数字复核 ${fixRounds}`
      const filingArg = filingPaths.length
        ? `, filing_paths=${JSON.stringify(filingPaths)}`
        : ''
      const auditPrompt = [
        `对 ${C}（${T}）候选模型 ${candidatePath}（sha256：${modelSha || '见账本'}）执行服务端历史披露数字核验（仅提示、不修改模型文件）。`,
        `直接调用服务端工具 \`check_model_numbers(model_path="${candidatePath}", ticker="${T}", research_dir="${R}", coord_map_path="${coordMapPath}", mode="${effMode}"${filingArg})\`。`,
        `工具会自动把结果写入 ${auditJsonPath} 与 ${auditMdPath}。`,
        `严格按工具返回 JSON 回传：files（含 ${auditJsonPath} 与 ${auditMdPath}）、summary、audit_json_path、audit_md_path、model_sha256、match_count、possible_mismatch_count、missing_evidence_count、possible_mismatch_items、missing_evidence_items。`,
      ].join('\n')

      const auditRes = await _mSafeAgent(auditPrompt, {
        agentType: 'general-purpose',
        label: auditLabel,
        phase: auditPhase,
        schema: _MODEL_AUDIT_SCHEMA,
      })
      const auditSha = auditRes ? _mValidSha(auditRes.model_sha256) : null
      const auditFilesOk = Boolean(
        auditRes &&
        _mHasPath(auditRes.files, auditJsonPath, W) &&
        _mHasPath(auditRes.files, auditMdPath, W)
      )
      // 从与候选完整哈希匹配的磁盘报告读取三态计数（只提示，不写入 mergedActionable）
      const diskAudit = await _mReadAuditReportOnDisk(R, modelSha, W)
      const diskAuditChecked = Boolean(diskAudit && diskAudit.available)
      const diskAuditValid = Boolean(diskAuditChecked && diskAudit.ok && diskAudit.counts)
      const childShaMismatch = Boolean(modelSha && auditSha && auditSha !== modelSha)

      if (!auditRes || !auditFilesOk || childShaMismatch || (diskAuditChecked && !diskAuditValid)) {
        auditFailedThisRound = true
        _mPushUnique(failedStages, 'audit')
      } else {
        _mRemoveItem(failedStages, 'audit')
        _mPushUnique(artifacts, auditJsonPath)
        _mPushUnique(artifacts, auditMdPath)
        let effPossibleMismatchCnt = typeof auditRes.possible_mismatch_count === 'number' ? auditRes.possible_mismatch_count : 0
        let effPossibleMismatchItems = Array.isArray(auditRes.possible_mismatch_items) ? auditRes.possible_mismatch_items : []
        let effMissingItems = Array.isArray(auditRes.missing_evidence_items) ? auditRes.missing_evidence_items : []
        if (diskAuditChecked && diskAuditValid) {
          const dCounts = diskAudit.counts
          if (
            auditRes.match_count !== dCounts.MATCH ||
            auditRes.possible_mismatch_count !== dCounts.POSSIBLE_MISMATCH ||
            auditRes.missing_evidence_count !== dCounts.MISSING_EVIDENCE
          ) {
            log(
              `[modeling] 数字核验子任务回传计数（MATCH=${auditRes.match_count}, POSSIBLE_MISMATCH=${auditRes.possible_mismatch_count}, MISSING=${auditRes.missing_evidence_count}）与磁盘报告（MATCH=${dCounts.MATCH}, POSSIBLE_MISMATCH=${dCounts.POSSIBLE_MISMATCH}, MISSING=${dCounts.MISSING_EVIDENCE}）不一致，以磁盘报告为准`
            )
          }
          effPossibleMismatchCnt = dCounts.POSSIBLE_MISMATCH
          effPossibleMismatchItems = Array.isArray(diskAudit.possible_mismatch_items) && diskAudit.possible_mismatch_items.length
            ? diskAudit.possible_mismatch_items
            : effPossibleMismatchItems
          effMissingItems = Array.isArray(diskAudit.missing_evidence_items) && diskAudit.missing_evidence_items.length
            ? diskAudit.missing_evidence_items
            : effMissingItems
        }
        // POSSIBLE_MISMATCH 只作提示（写入报告、审查附件与交付遗留清单），绝不进入 mergedActionable 修改回路
        if (effPossibleMismatchCnt > 0) {
          if (!Array.isArray(openByClass.possible_mismatch)) openByClass.possible_mismatch = []
          if (effPossibleMismatchItems.length > 0) {
            for (const pm of effPossibleMismatchItems) {
              _mPushUnique(openByClass.possible_mismatch, `[历史数字核验待核对 POSSIBLE_MISMATCH] ${pm}`)
            }
          } else {
            _mPushUnique(openByClass.possible_mismatch, `[历史数字核验待核对 POSSIBLE_MISMATCH] 发现 ${effPossibleMismatchCnt} 项历史数字待人工核对，见 ${auditMdPath}`)
          }
        }
        for (const me of effMissingItems) {
          _mPushUnique(openByClass.missing_evidence, `[历史数字核验 缺证据] ${me}`)
        }
      }
    }

    if (reviewEnabled) {
      // 阶段 5：零工具异族独立审查（dalton-model-reviewer + 驱动只读附件注入）
      const revPhase = setPhase(fixRounds === 0 ? '模型独立审查' : `模型独立复查 ${fixRounds}`)
      const revLabel = fixRounds === 0 ? '模型独立审查' : `模型独立复查 ${fixRounds}`
      // 派发前确认各报告属于当前候选完整哈希，旧报告或未生成报告按本轮缺证据处理，不注入给审查员
      const candidateAttach = [reviewPackPath, checkMdPath]
      const missingNotes = []
      if (auditEnabled) {
        if (!auditFailedThisRound) {
          candidateAttach.push(auditMdPath)
        } else {
          missingNotes.push(`${auditMdPath}（本轮历史数字核验未完成，旧报告已排除，按本轮缺证据处理）`)
        }
      }
      candidateAttach.push(consensusMdPath)
      const attCheck = await _mVerifyReviewAttachments(candidateAttach, modelSha, W)
      const attachList = Array.isArray(attCheck.valid_paths) ? attCheck.valid_paths : []
      for (const sm of Array.isArray(attCheck.stale_or_missing) ? attCheck.stale_or_missing : []) {
        if (sm && sm.path) {
          const why = sm.reason === 'stale_model_sha256'
            ? '盘上报告属于旧版候选而非当前候选，已排除并按本轮缺证据处理'
            : '本轮未生成，按本轮缺证据处理'
          missingNotes.push(`${sm.path}（${why}）`)
        }
      }
      const revPromptLines = [
        `请作为零工具独立模型审查员，仅依据系统只读附上的材料审查 ${C}（${T}）候选模型 ${candidatePath}（sha256：${modelSha || '见账本'}，第 ${fixRounds} 轮）。`,
        `核查驱动假设与指引自洽性、动态引用是否间接读取一致预期快照、一致预期超阈值差异理由是否有据，以及用户原始要求是否落实。`,
        `证据不足项请记入 notes（标明缺证据），不要判为 must_fix。严格返回 JSON：{verdict, summary, must_fix, notes}。`,
      ]
      if (missingNotes.length > 0) {
        revPromptLines.push(`本轮缺失或已排除的旧报告（按缺证据处理）：\n${missingNotes.map((m) => `- ${m}`).join('\n')}`)
      }

      const revOpts = {
        agentType: 'dalton-model-reviewer',
        label: revLabel,
        phase: revPhase,
        schema: _MODEL_REVIEW_VERDICT_SCHEMA,
        reviewDraft: candidatePath,
      }
      if (attachList.length > 0) {
        revOpts.attachFiles = attachList
      }
      const reviewRes = await _mSafeAgent(revPromptLines.join('\n'), revOpts)
      if (!reviewRes || (reviewRes.verdict !== 'pass' && reviewRes.verdict !== 'revise')) {
        reviewFailedThisRound = true
        _mPushUnique(failedStages, 'review')
      } else {
        latestReviewRes = reviewRes
        _mRemoveItem(failedStages, 'review')
        const mfList = Array.isArray(reviewRes.must_fix) ? reviewRes.must_fix.filter((x) => typeof x === 'string' && x.trim()) : []
        if (reviewRes.verdict === 'revise' && mfList.length > 0) {
          for (const mf of mfList) _mPushUnique(mergedActionable, `[独立审查 must_fix] ${mf}`)
        }
        if (Array.isArray(reviewRes.notes)) {
          for (const nt of reviewRes.notes) {
            if (typeof nt === 'string' && nt.trim()) {
              _mPushUnique(openByClass.missing_evidence, `[独立审查说明] ${nt.trim()}`)
            }
          }
        }
      }
    }

    // 仅在启用了任一 P1 阶段时同步更新 P1 账本；更新失败时写降级账本，绝不按原 P0 pass 放行
    if (auditEnabled || reviewEnabled) {
      p1Upd = await _mUpdateP1Ledger({
        workspaceDir: W,
        ticker: T,
        researchDir: R,
        candidatePath,
        enabledStages,
        auditFailed: auditFailedThisRound,
        reviewResult: latestReviewRes,
        reviewFailed: reviewFailedThisRound,
        reviewMode: reviewerMeta && reviewerMeta.review_mode ? reviewerMeta.review_mode : null,
        reviewNote: reviewerMeta && reviewerMeta.review_note ? reviewerMeta.review_note : null,
        modelingModel: reviewerMeta && reviewerMeta.modeling_model ? reviewerMeta.modeling_model : null,
        reviewerModel: reviewerMeta && reviewerMeta.reviewer_model ? reviewerMeta.reviewer_model : null,
        runId,
      })
      if (p1Upd && p1Upd.ok) {
        _mRemoveItem(failedStages, 'p1_ledger')
        if (p1Upd.remaining_issues_path) {
          remainingIssuesPath = _mNormPath(p1Upd.remaining_issues_path, W) || remPath
          _mPushUnique(artifacts, remainingIssuesPath)
        }
        if (p1Upd.review_mode || p1Upd.reviewer_model || p1Upd.modeling_model) {
          reviewerMeta = {
            ...(reviewerMeta || {}),
            ...(p1Upd.review_mode ? { review_mode: p1Upd.review_mode } : {}),
            ...(p1Upd.review_note !== undefined ? { review_note: p1Upd.review_note } : {}),
            ...(p1Upd.modeling_model ? { modeling_model: p1Upd.modeling_model } : {}),
            ...(p1Upd.reviewer_model ? { reviewer_model: p1Upd.reviewer_model } : {}),
          }
        }
        if (Array.isArray(p1Upd.failed_stages)) {
          const nextFs = []
          for (const fs of p1Upd.failed_stages) {
            if (typeof fs === 'string' && fs.trim()) _mPushUnique(nextFs, fs.trim())
          }
          failedStages.splice(0, failedStages.length, ...nextFs)
        }
        if (
          p1Upd.audit_counts &&
          p1Upd.audit_counts.POSSIBLE_MISMATCH > 0 &&
          Array.isArray(p1Upd.audit_possible_mismatch_items)
        ) {
          if (!Array.isArray(openByClass.possible_mismatch)) openByClass.possible_mismatch = []
          for (const pm of p1Upd.audit_possible_mismatch_items) {
            _mPushUnique(openByClass.possible_mismatch, `[历史数字核验待核对 POSSIBLE_MISMATCH] ${pm}`)
          }
        }
      } else {
        p1LedgerOk = false
        _mPushUnique(failedStages, 'p1_ledger')
        if (auditEnabled && auditFailedThisRound) _mPushUnique(failedStages, 'audit')
        if (reviewEnabled && reviewFailedThisRound) _mPushUnique(failedStages, 'review')
        const p1ErrDetail = p1Upd && p1Upd.error ? `（${_mClipErrorDetail(p1Upd.error)}）` : ''
        const fbP1 = await writeFallbackLedger({
          workspaceDir: W,
          workspaceRoot: serverRun.workspaceRoot,
          ticker: T,
          researchDir: R,
          progressPath,
          workflow: wfName,
          mode: effMode,
          candidatePath,
          baselinePath,
          expectedModelSha: modelSha,
          kind: 'modeling',
          failedStages,
          enabledStages,
          runId,
          fixRounds,
          reviewResult: latestReviewRes,
          reviewMode: reviewerMeta && reviewerMeta.review_mode ? reviewerMeta.review_mode : null,
          reviewNote: reviewerMeta && reviewerMeta.review_note ? reviewerMeta.review_note : null,
          modelingModel: reviewerMeta && reviewerMeta.modeling_model ? reviewerMeta.modeling_model : null,
          reviewerModel: reviewerMeta && reviewerMeta.reviewer_model ? reviewerMeta.reviewer_model : null,
          reason: `P1 账本更新失败（${failedStages.join(',')}）${p1ErrDetail}，已保留可读候选并写入降级账本`,
          phaseLabel: chkPhase,
        })
        if (fbP1 && fbP1.ok) {
          for (const a of fbP1.artifacts) _mPushUnique(artifacts, a)
          remainingIssuesPath = fbP1.remaining_issues_path || remPath
          if (Array.isArray(fbP1.failed_stages)) {
            const nextFs = []
            for (const fs of fbP1.failed_stages) {
              if (typeof fs === 'string' && fs.trim()) _mPushUnique(nextFs, fs.trim())
            }
            failedStages.splice(0, failedStages.length, ...nextFs)
          }
        }
      }
    }

    actionableIssues = mergedActionable
    openByClass.actionable = mergedActionable
    const actionableCount = mergedActionable.length
    const chkRoundClean = Boolean(
      chk.readable &&
      chk.final_status !== 'failed_unusable' &&
      (chk.actionable_count || 0) === 0
    )
    const p1Pass = (!auditEnabled && !reviewEnabled)
      ? true
      : Boolean(p1LedgerOk && p1Upd && p1Upd.ok && p1Upd.final_status === 'pass')
    const terminalPass = (auditEnabled || reviewEnabled)
      ? Boolean(chkRoundClean && p1Pass)
      : (chk.final_status === 'pass')
    if (failedStages.length === 0 && actionableCount === 0 && terminalPass) {
      finalStatus = 'pass'
      remainingIssuesPath = null
      _mRemoveItem(artifacts, remPath)
      break
    }

    const hasNonP1LedgerFailure = failedStages.some((s) => s !== 'p1_ledger')
    if (actionableCount > 0 && fixRounds < 2 && !hasNonP1LedgerFailure) {
      fixRounds += 1
      const fixPhase = setPhase(`模型修改 ${fixRounds}`)
      const fixFpPath = `${dumpDir}/${T}-fix${fixRounds}-fingerprint.json`
      const sameAsStart = Boolean(baselinePath && _mNormPath(candidatePath, W) === _mNormPath(baselinePath, W))
      const editInPlaceArgs = sameAsStart
        ? `--coord-map-out "${coordMapPath}"`
        : `--out "${candidatePath}" --in-place --prior-coord-map "${coordMapPath}" --coord-map-out "${coordMapPath}"`
      const fixShaArg = modelSha ? ` --expected-baseline-sha256 "${modelSha}"` : ''
      const fixRefSources = [checkMdPath]
      const fixReviewPhrase = reviewEnabled ? '与独立审查意见' : ''
      const fixPrompt = [
        `根据本轮范围检查报告 ${fixRefSources.join('、')}${fixReviewPhrase}，仅修复以下「本轮可修（actionable）」问题（第 ${fixRounds}/2 轮；不改动基线遗留、缺证据与不适用项）：`,
        actionableIssues.map((it) => `- ${it}`).join('\n'),
        `操作要求（必须以当前候选 ${candidatePath} 为基础应用增量，保留前序写入的实际值、扩列与预测）：`,
        `1) 先对当前候选重新提取指纹：\`python3 .agents/skills/dalton-model/scripts/model_fingerprint.py "${candidatePath}" --ticker "${T}" --out "${fixFpPath}"\`；`,
        `2) 通过 \`python3 .agents/skills/dalton-model/scripts/model_edit.py apply --baseline "${candidatePath}" --ticker "${T}" --plan "<fix_plan_${fixRounds}.json>" ${editInPlaceArgs} --workspace-dir "${W}" --fingerprint "${fixFpPath}"${fixShaArg} --mode "${effMode}"${editRunIdArg}\` 在当前候选模型上定点应用增量并合并坐标映射，完成母本缓存恢复与复算写回；`,
        `3) 按最新模型哈希重跑 \`python3 .agents/skills/dalton-model/scripts/model_consensus.py diff --model "<最新候选路径>" --ticker "${T}" --research-dir "${R}"${consensusPath ? ` --consensus "${consensusPath}"` : ''}${thresholdArg}\` 刷新 ${consensusMdPath} 与 ${consensusJsonPath}；`,
        `4) 返回更新后的 files、candidate_path、model_sha256、recalc_status 与 consensus_diff_generated。`,
      ].join('\n')

      const preFixPair = verifiedPair ? { ...verifiedPair } : null
      const fixRes = await _mSafeAgent(fixPrompt, {
        agentType: 'general-purpose',
        label: `模型修改 ${fixRounds}`,
        phase: fixPhase,
        schema: _MODEL_FIX_SCHEMA,
      })

      // 候选路径始终固定为已绑定的 candidatePath，绝不接受修改子任务自报其他路径替换；
      // 无论修改子任务正常返回、超时返空还是自报路径不符，都必须对已绑定路径重新核验回执、坐标映射与实测哈希：
      // 续跑时若修改子任务未写盘就退出、盘面与修改前核验过的文件对完全一致，则保留该候选并降级交付；
      // 盘面只要有变化，就要求完整的新发布证据（否则停止交付）。
      const rawFixCand = fixRes ? _mNormPath(fixRes.candidate_path, W) : null
      const fixPathMismatch = Boolean(rawFixCand && !_mSameBoundPath(rawFixCand, candidatePath, W))
      if (fixPathMismatch) {
        log(`[modeling] 第 ${fixRounds} 轮模型修改自报路径 ${rawFixCand} 与已绑定路径 ${candidatePath} 不一致，拒绝替换候选并重新核验已绑定路径`)
      }
      const fixProbe = await _mProbeCandidateOnDisk(
        candidatePath,
        W,
        fixPhase,
        '核验候选落盘',
        runId,
        true,
        progressPath,
        `模型修改 ${fixRounds}`,
        serverRun.runDir,
        serverRun.resumedFrom,
        transitionReceiptPath,
        coordMapPath,
        preFixPair
      )
      const fixDiskVerified = Boolean(
        fixProbe && fixProbe.verified && fixProbe.readable && fixProbe.model_sha256 && fixProbe.run_matched
      )
      if (!fixDiskVerified) {
        _mPushUnique(failedStages, 'fix')
        const fixProbeLabel =
          fixProbe && fixProbe.error_category
            ? _mErrorCategoryLabel(fixProbe.error_category)
            : '核验失败'
        const fixUnusableReason = !fixProbe || !fixProbe.verified
          ? `第 ${fixRounds} 轮模型修改后已绑定候选核验${fixProbeLabel}（未核验），停止交付`
          : (!fixProbe.readable
              ? `第 ${fixRounds} 轮模型修改后已绑定候选不可读，停止交付`
              : `第 ${fixRounds} 轮模型修改后已绑定候选工作簿、coord_map 或发布回执不一致，停止交付`)
        return failUnusable(fixUnusableReason, failedStages, {
          baseline_path: baselinePath,
          baseline_sha256: baselineSha,
          consensus_path: consensusPath,
          fix_rounds: fixRounds,
          artifacts,
          run_id: runId,
        })
      }

      // 盘面已确认成对核验通过：立即用实测哈希更新 modelSha 与 verifiedPair，确保最终返回值与账本使用同一个实测哈希
      modelSha = fixProbe.model_sha256
      verifiedPair = {
        model_sha256: fixProbe.model_sha256,
        coord_map_sha256: fixProbe.coord_map_sha256 || (preFixPair && preFixPair.coord_map_sha256) || null,
        receipt_run_id: fixProbe.receipt_run_id || (preFixPair && preFixPair.receipt_run_id) || null,
      }
      if (!fixRes || fixPathMismatch) {
        _mPushUnique(failedStages, 'fix')
        const fixErr = _mGetLastError(`模型修改 ${fixRounds}`) || (fixProbe && fixProbe.dispatch_error) || null
        const fixErrLabel = fixErr ? _mErrorCategoryLabel(fixErr.category) : '超时或返回空'
        const fixFailReason = fixPathMismatch
          ? `第 ${fixRounds} 轮模型修改自报路径与已绑定路径不一致，已按核验通过的已绑定候选降级交付`
          : `第 ${fixRounds} 轮模型修改${fixErrLabel}，已核验当前盘上已绑定候选并降级交付`
        const fb = await writeFallbackLedger({
          workspaceDir: W,
          workspaceRoot: serverRun.workspaceRoot,
          ticker: T,
          researchDir: R,
          progressPath,
          workflow: wfName,
          mode: effMode,
          candidatePath,
          baselinePath,
          expectedModelSha: modelSha,
          kind: 'modeling',
          failedStages,
          enabledStages,
          runId,
          fixRounds,
          reason: fixFailReason,
          phaseLabel: fixPhase,
        })
        if (!runId && fb.run_id) runId = fb.run_id
        for (const a of fb.artifacts) _mPushUnique(artifacts, a)
        if (!fb.ok || fb.final_status === 'failed_unusable') {
          return failUnusable(fb.reason || '修改阶段超时且降级账本未确认落盘', failedStages, {
            candidate_path: candidatePath,
            model_sha256: modelSha,
            baseline_path: baselinePath,
            baseline_sha256: baselineSha,
            consensus_path: consensusPath,
            fix_rounds: fixRounds,
            artifacts,
            run_id: runId,
          })
        }
        modelSha = fb.model_sha256 || modelSha
        if (Array.isArray(fb.failed_stages)) {
          const nextFs = []
          for (const fs of fb.failed_stages) {
            if (typeof fs === 'string' && fs.trim()) _mPushUnique(nextFs, fs.trim())
          }
          failedStages.splice(0, failedStages.length, ...nextFs)
        }
        finalStatus = fb.final_status
        remainingIssuesPath = fb.remaining_issues_path
        break
      }
      if (fixRes.recalc_status === 'recalc_failed') _mPushUnique(failedStages, 'recalc')
      if (fixRes.consensus_diff_generated === false) _mPushUnique(failedStages, 'consensus')
      if (_mHasPath(fixRes.files, consensusMdPath, W)) _mPushUnique(artifacts, consensusMdPath)
      if (_mHasPath(fixRes.files, consensusJsonPath, W)) _mPushUnique(artifacts, consensusJsonPath)
      continue
    }

    finalStatus = 'delivered_with_open_issues'
    remainingIssuesPath = remainingIssuesPath || _mNormPath(chk.remaining_issues_path, W) || (chkRemOk ? remPath : null)
    if (remainingIssuesPath && _mHasPath(chk.files, remainingIssuesPath, W)) {
      _mPushUnique(artifacts, remainingIssuesPath)
    }
    break
  }

  // -------------------------------------------------------------------------
  // 深度链笔记：model-delta.md（在可读候选确立后生成；超时则写降级账本记 model_delta）
  // -------------------------------------------------------------------------
  if (deepNotes && candidatePath && finalStatus !== 'failed_unusable') {
    const deltaPhase = setPhase('模型变动拆解')
    const deltaPrompt = [
      `${extraCtx}基于最终候选模型 ${candidatePath}（sha256：${modelSha || '见账本'}）与起点模型 ${baselinePath || startModelPath}，结合 ${checkMdPath} 与 ${consensusMdPath}，按 .agents/skills/dalton-model/references/forecast-rules.md 第 13 节的只读分解口径，复用建模阶段已写入的工作簿变更记录输出当季预测偏差分解、预测变动桥（Estimate Walk）及估值变化说明至 ${modelDeltaPath}（至少 50 字节；只读不修改已核验锁定哈希的模型文件）。`,
      `返回 JSON：files（含 ${modelDeltaPath}）与 summary。`,
    ].join('\n')

    const deltaRes = await _mSafeAgent(deltaPrompt, {
      agentType: 'general-purpose',
      label: '模型变动拆解',
      phase: deltaPhase,
      schema: _MODEL_NOTE_SCHEMA,
    })

    if (deltaRes && _mHasPath(deltaRes.files, modelDeltaPath, W)) {
      _mPushUnique(artifacts, modelDeltaPath)
    } else {
      _mPushUnique(failedStages, 'model_delta')
      const fb = await writeFallbackLedger({
        workspaceDir: W,
        workspaceRoot: serverRun.workspaceRoot,
        ticker: T,
        researchDir: R,
        progressPath,
        workflow: wfName,
        mode: effMode,
        candidatePath,
        baselinePath,
        expectedModelSha: modelSha,
        kind: 'modeling',
        failedStages,
        enabledStages,
        runId,
        fixRounds,
        reason: '模型变动拆解（model-delta.md）生成超时或未产出，已保留可读候选并按带问题交付',
        phaseLabel: deltaPhase,
      })
      if (!runId && fb.run_id) runId = fb.run_id
      for (const a of fb.artifacts) _mPushUnique(artifacts, a)
      if (!fb.ok || fb.final_status === 'failed_unusable') {
        return failUnusable(fb.reason || 'model-delta.md 缺失且降级账本未确认落盘', failedStages, {
          candidate_path: candidatePath,
          model_sha256: modelSha,
          baseline_path: baselinePath,
          baseline_sha256: baselineSha,
          consensus_path: consensusPath,
          fix_rounds: fixRounds,
          artifacts,
          run_id: runId,
        })
      }
      modelSha = fb.model_sha256 || modelSha
      if (Array.isArray(fb.failed_stages)) {
        const nextFs = []
        for (const fs of fb.failed_stages) {
          if (typeof fs === 'string' && fs.trim()) _mPushUnique(nextFs, fs.trim())
        }
        failedStages.splice(0, failedStages.length, ...nextFs)
      }
      finalStatus = fb.final_status
      remainingIssuesPath = fb.remaining_issues_path
    }
  }

  // 交付前直读终态账本，核对 run_id、候选路径与实测哈希完全一致；任一项不一致绝不返回 ok: true
  if (finalStatus === 'pass' || finalStatus === 'delivered_with_open_issues') {
    const finalLedgerCheck = await _mVerifyTerminalLedgerOnDisk({
      workspaceDir: W,
      workspaceRoot: serverRun.workspaceRoot,
      ledgerPath,
      candidatePath,
      expectedModelSha: modelSha,
      expectedRunId: runId,
      expectedStatus: finalStatus,
      remPath: remainingIssuesPath || remPath,
    })
    if (!finalLedgerCheck.ok) {
      return failUnusable(finalLedgerCheck.reason, failedStages, {
        candidate_path: candidatePath,
        model_sha256: finalLedgerCheck.model_sha256 || modelSha,
        baseline_path: baselinePath,
        baseline_sha256: baselineSha,
        consensus_path: consensusPath,
        fix_rounds: fixRounds,
        artifacts,
        run_id: runId,
      })
    }
    modelSha = finalLedgerCheck.model_sha256 || modelSha
    if (Array.isArray(finalLedgerCheck.failed_stages)) {
      const nextFs = []
      for (const fs of finalLedgerCheck.failed_stages) {
        if (typeof fs === 'string' && fs.trim()) _mPushUnique(nextFs, fs.trim())
      }
      failedStages.splice(0, failedStages.length, ...nextFs)
    }
    // 交付收尾结算（仅辅助，剩余时间不足安全余量时直接跳过、时间够时各自限超时，绝不拖到整体超时）：
    // 1) 在交付时按最终模型实际单元格核对预填计划是否仍有至少一格保留预填值，据此判定 actuals.used
    let checkUsedSkippedForBudget = false
    if (actualsPlanPath && !fellBackToManualStage2a && candidatePath) {
      const checkTimeout = _mActualsStepTimeout(serverRun.runDeadlineAt)
      if (checkTimeout <= 0) {
        const budgetReason = `剩余时间不足（不足 ${_ACTUALS_FINALIZE_RESERVE_S} 秒余量），已跳过最终模型预填核对`
        log(`[modeling] ${budgetReason}`)
        actualsInfo = _mEmptyActuals(budgetReason)
        actualsInfo.check_used = { status: 'skipped', reason: budgetReason }
        checkUsedSkippedForBudget = true
      } else {
        const usedCheck = await _mCheckActualsUsedOnFinalModel(
          candidatePath,
          actualsPlanPath,
          coordMapPath,
          W,
          checkTimeout
        )
        if (usedCheck && usedCheck.ok && usedCheck.used && actualsPrepMeta) {
          actualsInfo = {
            used: true,
            period: actualsPrepMeta.period,
            period_end: actualsPrepMeta.period_end,
            filled_cells: actualsPrepMeta.filled_cells,
            derived_cells: actualsPrepMeta.derived_cells,
            pending_rows: actualsPrepMeta.pending_rows,
            report_path: actualsPrepMeta.report_path,
            skipped_reason: null,
          }
          if (actualsPrepMeta.report_path) {
            _mPushUnique(artifacts, actualsPrepMeta.report_path)
          }
        } else {
          const notUsedReason =
            (usedCheck && usedCheck.reason) ||
            stage2aActualsSkipReason ||
            '最终模型未保留预填计划写入的数值，已按未使用自动填充处理'
          actualsInfo = _mEmptyActuals(notUsedReason)
        }
      }
    }
    // 2) 不论 actuals.used 为真还是为假，仅在交付前用最终候选与累计坐标图做一次坐标迁移并重算 mapping.json 的 pending_cells
    if (candidatePath) {
      const pendingTimeout = _mActualsStepTimeout(serverRun.runDeadlineAt)
      if (pendingTimeout <= 0) {
        const budgetReason = `剩余时间不足（不足 ${_ACTUALS_FINALIZE_RESERVE_S} 秒余量），已跳过待定格收尾同步`
        log(`[modeling] ${budgetReason}`)
        actualsInfo.pending_sync = { status: 'skipped', reason: budgetReason }
      } else {
        // No per-step timeout here: a timed-out write could still land after the
        // next run updated mapping.json. It is a quick local file update; the
        // budget check above already skips it when the run is near its deadline.
        const pendingSyncRes = await _mReconcileActualsPending(
          candidatePath,
          coordMapPath,
          T,
          W,
          null
        )
        if (pendingSyncRes && pendingSyncRes.ok === false) {
          const syncErr = pendingSyncRes.error || '收尾同步待定格失败'
          actualsInfo.pending_sync = { status: 'failed', reason: syncErr }
          actualsInfo.pending_sync_reason = syncErr
        }
      }
    }
    // 3) 可选合计行核对（verify）在交付时独立执行：剩余时间不足则跳过，超时、报错或无输出仅记 actuals.verify 失败原因，不影响建模与 pass 判定
    if (candidatePath && (actualsInfo.used || checkUsedSkippedForBudget)) {
      const verifyTimeout = _mActualsStepTimeout(serverRun.runDeadlineAt)
      if (checkUsedSkippedForBudget || verifyTimeout <= 0) {
        const budgetReason = `剩余时间不足（不足 ${_ACTUALS_FINALIZE_RESERVE_S} 秒余量），已跳过合计行核对`
        log(`[modeling] ${budgetReason}`)
        actualsInfo.verify = { status: 'skipped', reason: budgetReason }
      } else {
        const verifyRep = actualsReportPath || actualsFillReportPath
        const verifyRes = await _mVerifyActualsOnDelivery(
          candidatePath,
          actualsPeriods,
          verifyRep,
          T,
          W,
          verifyTimeout
        )
        if (verifyRes && verifyRes.ok && verifyRes.status === 'ok') {
          actualsInfo.verify = {
            status: 'ok',
            checked: typeof verifyRes.checked === 'number' ? verifyRes.checked : 0,
            matched: typeof verifyRes.matched === 'number' ? verifyRes.matched : 0,
            mismatched: typeof verifyRes.mismatched === 'number' ? verifyRes.mismatched : 0,
            uncalculated: typeof verifyRes.uncalculated === 'number' ? verifyRes.uncalculated : 0,
            missing_disclosed: typeof verifyRes.missing_disclosed === 'number' ? verifyRes.missing_disclosed : 0,
            report_path: verifyRes.report_path || verifyRep,
            reason: null,
          }
        } else {
          actualsInfo.verify = {
            status: 'failed',
            reason: (verifyRes && verifyRes.reason) || '合计行核对失败或无输出',
          }
        }
      }
    }
  }

  return {
    ok: finalStatus === 'pass' || finalStatus === 'delivered_with_open_issues',
    status: finalStatus,
    mode: effMode,
    candidate_path: candidatePath,
    model_sha256: modelSha,
    baseline_path: baselinePath,
    baseline_sha256: baselineSha,
    consensus_path: consensusPath,
    fix_rounds: fixRounds,
    failed_stages: failedStages,
    artifacts,
    actionable_issues: actionableIssues,
    open_issues_by_class: openByClass,
    missing_required_sheets: missingRequiredSheets,
    remaining_issues_path: remainingIssuesPath,
    summary_10lines: summary10,
    run_id: runId,
    actuals: actualsInfo,
    review_mode: reviewerMeta && reviewerMeta.review_mode ? reviewerMeta.review_mode : null,
    review_note: reviewerMeta && reviewerMeta.review_note ? reviewerMeta.review_note : null,
    failure_reason: null,
  }
  } finally {
    // 无论成功发布还是失败退出，统一清理本次发布回执 temp_files 中列出的临时文件并回写回执
    const cleanupTargets = []
    if (candidatePath) cleanupTargets.push(candidatePath)
    if (plannedCandPath && plannedCandPath !== candidatePath) cleanupTargets.push(plannedCandPath)
    for (const target of cleanupTargets) {
      await _mCleanupReceiptTempFiles(target, W, runId)
    }
  }
}

async function reviseModelForReport(ctx) {
  const W = ctx.workspaceDir || '.'
  const T = String(ctx.ticker || '').trim().toUpperCase()
  const R = ctx.researchDir
  const progressPath = ctx.progressPath || `${R}/.progress.json`
  const wfName = ctx.workflow || 'full-coverage'
  const effMode = ctx.mode === 'build' ? 'build' : 'update'
  const currentModelPath = _mNormPath(ctx.currentModelPath, W)
  const currentModelSha = _mValidSha(ctx.currentModelSha256)
  const currentStatus = ctx.currentStatus || 'pass'
  const currentArtifacts = Array.isArray(ctx.currentArtifacts) ? ctx.currentArtifacts.slice() : []
  const consensusPath = _mNormPath(ctx.consensusPath, W)
  const consensusThresholds = ctx.consensusThresholds || null
  const priorFailedStages = Array.isArray(ctx.priorFailedStages) ? ctx.priorFailedStages : []
  const reportPath = ctx.reportPath
  const reviewFeedback = ctx.reviewFeedback
  const extraSyncPaths = Array.isArray(ctx.extraSyncPaths) ? ctx.extraSyncPaths.filter(Boolean) : []
  const phaseLabel = ctx.phaseLabel || '修订'
  const serverRun = _mServerBoundRunContext(ctx)
  const revAllEnabled = _mEnabledStages(ctx)
  const auditEnabled = revAllEnabled.includes('audit')
  const revEnabledStages = auditEnabled ? ['check', 'consensus', 'audit'] : ['check', 'consensus']
  const revFilingPaths = _mCollectFilingPaths(ctx, null, W)
  let runId = serverRun.runId || (ctx.runId && String(ctx.runId).trim() ? String(ctx.runId).trim() : null)
  if (!runId) {
    runId = await _mReadLiveRunId(progressPath, phaseLabel)
  }

  // Carry forward still-unrecovered deep-update note failures (mapping / model_delta)
  const carriedNoteFailures = []
  for (const st of ['mapping', 'model_delta']) {
    if (priorFailedStages.includes(st)) _mPushUnique(carriedNoteFailures, st)
  }

  const dumpDir = `${R}/model_dump`
  const ledgerPath = `${dumpDir}/model-verification.json`
  const checkMdPath = `${dumpDir}/model-check.md`
  const reviewPackPath = `${dumpDir}/model-review-pack.md`
  const consensusMdPath = `${dumpDir}/consensus-diff.md`
  const consensusJsonPath = `${dumpDir}/consensus-diff.json`
  const auditJsonPath = `${dumpDir}/model-audit.json`
  const auditMdPath = `${dumpDir}/model-audit.md`
  const remPath = `${dumpDir}/remaining-issues.md`
  const coordMapPath = `${dumpDir}/coord_map.json`
  const transitionReceiptPath = `${dumpDir}/consensus-snapshot-receipt.json`
  const revFpPath = `${dumpDir}/${T}-rev-fingerprint.json`

  const thresholdArg = consensusThresholds
    ? ` --thresholds '${typeof consensusThresholds === 'string' ? consensusThresholds : JSON.stringify(consensusThresholds)}'`
    : ''
  const syncClause = extraSyncPaths.length
    ? `以及 ${extraSyncPaths.join('、')}`
    : ''
  const baseShaArg = currentModelSha ? ` --expected-baseline-sha256 "${currentModelSha}"` : ''

  const fallbackOnCurrent = async (failedStagesList, reasonText, openIssueMsg, expectedShaOverride = null) => {
    if (!currentModelPath) {
      return {
        ok: false,
        changed: false,
        modelPath: null,
        modelSha256: null,
        reportSha256: null,
        status: 'failed_unusable',
        openIssues: [openIssueMsg],
        artifacts: currentArtifacts,
        failedStages: failedStagesList,
        remainingIssuesPath: null,
        runId,
      }
    }
    const targetSha = _mValidSha(expectedShaOverride) || currentModelSha
    const fb = await writeFallbackLedger({
      workspaceDir: W,
      workspaceRoot: serverRun.workspaceRoot,
      ticker: T,
      researchDir: R,
      progressPath,
      workflow: wfName,
      mode: effMode,
      candidatePath: currentModelPath,
      baselinePath: currentModelPath,
      expectedModelSha: targetSha,
      kind: 'report_revision',
      failedStages: failedStagesList,
      runId,
      reason: reasonText,
      phaseLabel,
    })
    if (!runId && fb.run_id) runId = fb.run_id
    const arts = currentArtifacts.slice()
    for (const a of fb.artifacts) _mPushUnique(arts, a)
    if (!fb.ok || fb.final_status === 'failed_unusable') {
      return {
        ok: false,
        changed: false,
        modelPath: currentModelPath,
        modelSha256: fb.model_sha256 || targetSha,
        reportSha256: null,
        status: 'failed_unusable',
        openIssues: [fb.reason || `${openIssueMsg}且降级账本未确认落盘`],
        artifacts: arts,
        failedStages: failedStagesList,
        remainingIssuesPath: fb.remaining_issues_path,
        runId,
      }
    }
    return {
      ok: true,
      changed: false,
      modelPath: currentModelPath,
      modelSha256: fb.model_sha256 || targetSha,
      reportSha256: null,
      status: fb.final_status,
      openIssues: [openIssueMsg],
      artifacts: arts,
      failedStages: failedStagesList,
      remainingIssuesPath: fb.remaining_issues_path,
      runId,
    }
  }

  // -------------------------------------------------------------------------
  // 派发 0：父流程先绑定合法下一版本路径并写入 --out（独立记录，续跑不重复递增版本）
  // 没有拿到合法 next_path（非空 .xlsx 且不等于 currentModelPath）绝不派发改模！
  // -------------------------------------------------------------------------
  const failedStages = [...carriedNoteFailures]
  const revKey = String(currentModelPath || 'base').replace(/[^a-zA-Z0-9._-]/g, '_')
  const revPlannedRecord = `${dumpDir}/rev-planned-${revKey}.json`
  const rawPlannedNext = currentModelPath
    ? await _mResolveNextModelPath(W, T, currentModelPath, revPlannedRecord, phaseLabel, '计算联动新路径')
    : null
  const plannedNextPath = _mValidModelOutPath(rawPlannedNext, currentModelPath, W)
  if (!plannedNextPath) {
    _mPushUnique(failedStages, 'report_revision')
    return await fallbackOnCurrent(
      failedStages,
      '报告联动改模下一版本输出路径绑定失败（未获得合法 next_path），未派发改模，保留当前可读模型并补写降级账本',
      '报告联动改模下一版本输出路径绑定失败'
    )
  }
  let nextPath = null
  try {
  const revOutArg = ` --out "${plannedNextPath}"`
  const revRunIdArg = serverRun.runId
    ? ` --run-id "${serverRun.runId}"`
    : (progressPath ? ` --progress-path "${progressPath}"` : '')

  // -------------------------------------------------------------------------
  // 派发 1：仅重提指纹 + 改模落盘（按预绑路径独立实测可读性与哈希后，再分别派发差异刷新与报告同步）
  // 子任务 label 固定使用「模型联动修订」，避免命中 check_done 的审稿收集正则（审稿|复审）
  // -------------------------------------------------------------------------
  const editPrompt = [
    `评估报告审稿意见是否需要联动修改模型（目标公司 ${T}，当前模型 ${currentModelPath}${currentModelSha ? `，sha256：${currentModelSha}` : ''}，预绑定下一版本路径 ${plannedNextPath}，报告 ${reportPath}）。`,
    `1) 若审稿意见仅涉及文字表达、无需改动模型数字或驱动假设：核对 ${currentModelPath} 哈希未变，不修改模型与报告文件，直接返回 changed=false、model_path="${currentModelPath}"、model_sha256。`,
    `2) 若审稿意见要求调整模型数字、驱动假设或勾稽（本步只做重提指纹与改模落盘，暂不刷新差异表也不改写报告，确认新候选后再分别执行）：`,
    `   a) 先对当前候选模型重新提取指纹：\`python3 .agents/skills/dalton-model/scripts/model_fingerprint.py "${currentModelPath}" --ticker "${T}" --out "${revFpPath}"\`；`,
    `   b) 按 .agents/skills/dalton-model/SKILL.md 与 .agents/skills/dalton-model/references/rollforward.md，保持原件只读，调用 \`python3 .agents/skills/dalton-model/scripts/model_edit.py apply --baseline "${currentModelPath}" --ticker "${T}" --plan "<report_rev_plan.json>"${revOutArg} --workspace-dir "${W}" --fingerprint "${revFpPath}"${baseShaArg} --coord-map-out "${coordMapPath}" --mode update${revRunIdArg}\` 按原版本链规则另存下一版本并完成落盘前母本缓存恢复、落盘后可读性确认与复算写回。`,
    `审稿意见：\n${typeof reviewFeedback === 'string' ? reviewFeedback : JSON.stringify(reviewFeedback)}`,
    `返回 JSON：files（含新模型路径 ${plannedNextPath} 与 ${coordMapPath}）、summary、changed、model_path、model_sha256（64 位）、recalc_status。`,
  ].join('\n')

  const editRes = await _mSafeAgent(editPrompt, {
    agentType: 'general-purpose',
    label: '模型联动修订',
    phase: phaseLabel,
    schema: _MODEL_REV_EDIT_SCHEMA,
  })

  // 父流程始终先按预绑路径 plannedNextPath 与本轮 run_id 独立实测盘上可读性、发布记录与 SHA-256，再判断是否发生改动；
  // 绝不信任子任务回传的旧路径或自报哈希，也绝不把其他运行发布的文件认作本轮新候选。
  nextPath = null
  let nextSha = null
  const diskProbe = await _mProbeCandidateOnDisk(
    plannedNextPath,
    W,
    phaseLabel,
    '核验联动候选落盘',
    runId,
    true,
    progressPath,
    editRes ? '模型联动修订' : null,
    serverRun.runDir,
    serverRun.resumedFrom,
    transitionReceiptPath,
    coordMapPath
  )
  if (diskProbe.verified && diskProbe.readable && diskProbe.model_sha256 && diskProbe.run_matched) {
    nextPath = plannedNextPath
    nextSha = diskProbe.model_sha256
    const hasRecalcStatus = Boolean(
      editRes && typeof editRes.recalc_status === 'string' && editRes.recalc_status.trim()
    )
    if (!editRes || !hasRecalcStatus || editRes.recalc_status === 'recalc_failed') {
      _mPushUnique(failedStages, 'recalc')
    }
    if (!editRes) {
      log(`[modeling] 报告联动改模派发未回传，但预绑新候选 ${nextPath} 已由本轮落盘且可读，按已确认新候选继续`)
    } else if (!editRes.changed) {
      log(`[modeling] 报告联动改模回报 changed=false，但预绑新候选 ${nextPath} 已由本轮落盘且可读，按已确认新候选继续`)
    }
  } else if (!diskProbe.verified) {
    // 核验未通过或缺少本轮 run_id：按「未核验」处理，交由降级账本命令自己读盘，不提前终止报告修订
    _mPushUnique(failedStages, 'report_revision')
    const revProbeLabel = _mErrorCategoryLabel(diskProbe.error_category || 'other')
    return await fallbackOnCurrent(
      failedStages,
      runId
        ? `报告联动改模新候选核验${revProbeLabel}（未核验），保留当前模型并由降级账本命令直接读盘确认`
        : '缺少本轮 run_id，报告联动改模新候选按未核验处理且不采纳，保留当前模型并由降级账本命令直接读盘确认',
      runId
        ? `报告联动改模新候选核验${revProbeLabel}（未核验）`
        : '缺少本轮 run_id，报告联动改模新候选未核验'
    )
  } else if (editRes && !editRes.changed && (!diskProbe.exists || (diskProbe.readable && !diskProbe.run_matched))) {
    // 本轮未在预绑路径发布新候选且子任务声称未改：读盘实测当前模型可读性与哈希，绝不采用自报哈希
    const curProbe = await _mProbeCandidateOnDisk(currentModelPath, W, phaseLabel, '核验当前模型落盘', null, false)
    if (!curProbe.verified) {
      // 核验当前模型失败：按「未核验」处理，由降级账本命令直接读盘确认当前模型，不提前终止报告修订
      _mPushUnique(failedStages, 'report_revision')
      const curProbeLabel = _mErrorCategoryLabel(curProbe.error_category || 'other')
      return await fallbackOnCurrent(
        failedStages,
        `报告联动改模声称未改但当前模型核验${curProbeLabel}（未核验），已交由降级账本命令直接读盘确认当前模型`,
        `当前模型核验${curProbeLabel}（未核验）`
      )
    }
    if (!curProbe.readable || !curProbe.model_sha256) {
      return {
        ok: false,
        changed: false,
        modelPath: null,
        modelSha256: null,
        reportSha256: null,
        status: 'failed_unusable',
        openIssues: [
          curProbe.status === 'missing'
            ? '报告联动改模未产出新版本，且当前模型在盘上不存在'
            : '报告联动改模未产出新版本，且当前模型在盘上不可读',
        ],
        artifacts: currentArtifacts,
        failedStages: [...carriedNoteFailures, 'report_revision'],
        remainingIssuesPath: null,
        runId,
      }
    }
    if (currentModelSha && curProbe.model_sha256 !== currentModelSha) {
      // 哈希已变化：先核验当前路径在本轮的新发布证据，未通过则停下，绝不直接用新实测哈希覆盖原先核验过的哈希
      _mPushUnique(failedStages, 'report_revision')
      const freshCurProbe = await _mProbeCandidateOnDisk(
        currentModelPath,
        W,
        phaseLabel,
        '核验当前模型发布证据',
        runId,
        true,
        progressPath,
        null,
        serverRun.runDir,
        serverRun.resumedFrom,
        transitionReceiptPath,
        coordMapPath
      )
      if (
        !freshCurProbe.verified ||
        !freshCurProbe.readable ||
        !freshCurProbe.model_sha256 ||
        !freshCurProbe.run_matched
      ) {
        return {
          ok: false,
          changed: false,
          modelPath: currentModelPath,
          modelSha256: freshCurProbe.model_sha256 || curProbe.model_sha256,
          reportSha256: null,
          status: 'failed_unusable',
          openIssues: [
            !freshCurProbe.verified
              ? `当前模型盘上哈希已变化且发布证据核验失败（${_mErrorCategoryLabel(freshCurProbe.error_category || 'other')}），停止交付`
              : '当前模型盘上哈希与联动前核验过的哈希不一致，且缺少本轮有效发布证据，停止交付',
          ],
          artifacts: currentArtifacts,
          failedStages,
          remainingIssuesPath: null,
          runId,
        }
      }
      return await fallbackOnCurrent(
        failedStages,
        '报告联动改模声称未改，但当前模型盘上哈希与改前不一致且已核验本轮发布证据，已按新实测哈希补写降级账本',
        '当前模型盘上哈希与改前不一致（已核验本轮发布证据）',
        freshCurProbe.model_sha256
      )
    }
    // 模型哈希与联动前一致时，仍直接读取终态账本，核对服务端 run_id、绑定路径与联动前核验过的哈希
    const expectedReuseSha = currentModelSha || curProbe.model_sha256
    const expectedReuseStatus =
      currentStatus === 'pass' || currentStatus === 'delivered_with_open_issues' ? currentStatus : null
    const reuseRemPath = currentStatus === 'delivered_with_open_issues' ? remPath : null
    const editReportedRunId =
      typeof editRes.run_id === 'string' && editRes.run_id.trim() ? editRes.run_id.trim() : null
    const reuseLedgerCheck = await _mVerifyTerminalLedgerOnDisk({
      workspaceDir: W,
      workspaceRoot: serverRun.workspaceRoot,
      ledgerPath,
      candidatePath: currentModelPath,
      expectedModelSha: expectedReuseSha,
      expectedRunId: runId,
      expectedStatus: expectedReuseStatus,
      remPath: reuseRemPath,
      reportedRunId: editReportedRunId,
    })
    if (!reuseLedgerCheck.ok) {
      return {
        ok: false,
        changed: false,
        modelPath: currentModelPath,
        modelSha256: reuseLedgerCheck.model_sha256 || expectedReuseSha,
        reportSha256: null,
        status: 'failed_unusable',
        openIssues: [reuseLedgerCheck.reason],
        artifacts: currentArtifacts,
        failedStages: [...carriedNoteFailures, 'report_revision'],
        remainingIssuesPath: reuseRemPath,
        runId,
      }
    }
    const confirmedStatus = reuseLedgerCheck.final_status || currentStatus
    return {
      ok: true,
      changed: false,
      modelPath: currentModelPath,
      modelSha256: reuseLedgerCheck.model_sha256 || expectedReuseSha,
      reportSha256: null,
      status: confirmedStatus,
      openIssues: [],
      artifacts: currentArtifacts,
      failedStages: carriedNoteFailures,
      remainingIssuesPath: confirmedStatus === 'delivered_with_open_issues' ? remPath : null,
      runId,
    }
  } else if (!editRes) {
    _mPushUnique(failedStages, 'report_revision')
    return await fallbackOnCurrent(
      failedStages,
      diskProbe.exists && !diskProbe.run_matched
        ? '报告联动改模落盘子任务超时或返回空，且预绑路径文件非本轮发布，已保留当前可读模型并补写降级账本'
        : '报告联动改模落盘子任务超时或返回空且预绑路径未见可读新候选，已保留当前可读模型并补写降级账本',
      '报告联动改模落盘子任务超时或返回空'
    )
  } else if (!editRes.changed && diskProbe.exists) {
    _mPushUnique(failedStages, 'report_revision')
    return await fallbackOnCurrent(
      failedStages,
      '报告联动改模回报未改但预绑路径存在不可读文件，已保留当前可读模型并补写降级账本',
      '报告联动改模在预绑输出路径留下不可读文件'
    )
  } else {
    // editRes.changed === true，但预绑新路径盘上未见本轮发布的可读候选（不存在、不可读或属于其他运行）：
    // 绝不把旧路径或其他运行的候选认作本轮新候选，也不终止流程；对当前可读模型补写降级账本，终态为带问题交付，报告修订继续。
    _mPushUnique(failedStages, 'report_revision')
    return await fallbackOnCurrent(
      failedStages,
      diskProbe.exists && !diskProbe.run_matched
        ? '报告联动改模声称已改，但预绑输出路径文件属于其他运行而非本轮发布，已保留当前可读模型并补写降级账本'
        : '报告联动改模声称已改但预绑输出路径未产出可读新候选，已保留当前可读模型并补写降级账本',
      diskProbe.exists && !diskProbe.run_matched
        ? '报告联动改模预绑输出路径文件非本轮发布'
        : '报告联动改模未在预绑输出路径产出可读新候选模型'
    )
  }

  // -------------------------------------------------------------------------
  // 派发 2a：单独派发一致预期差异刷新，并按盘上实测证据落账
  // -------------------------------------------------------------------------
  const diffPrompt = [
    `已确认报告联动改模产出的新候选模型 ${nextPath}（sha256：${nextSha}），请仅执行一致预期差异刷新（不修改 .xlsx 模型文件与报告正文）：`,
    `运行 \`python3 .agents/skills/dalton-model/scripts/model_consensus.py diff --model "${nextPath}" --ticker "${T}" --research-dir "${R}"${consensusPath ? ` --consensus "${consensusPath}"` : ''}${thresholdArg}\` 刷新一致预期差异表 ${consensusMdPath} 与 ${consensusJsonPath}。`,
    `返回 JSON：files（含 ${consensusMdPath} 与 ${consensusJsonPath}）、summary、consensus_diff_generated。`,
  ].join('\n')

  await _mSafeAgent(diffPrompt, {
    agentType: 'general-purpose',
    label: '模型联动差异刷新',
    phase: phaseLabel,
    schema: _MODEL_REV_DIFF_SCHEMA,
  })
  const consProbe = await _mProbeConsensusOnDisk(
    consensusJsonPath,
    consensusMdPath,
    nextSha,
    W,
    phaseLabel,
    '核验差异表落盘'
  )
  const consMdOk = consProbe.md_ok
  const consJsonOk = consProbe.json_ok
  if (!consProbe.matched) {
    _mPushUnique(failedStages, 'consensus')
  }

  // -------------------------------------------------------------------------
  // 派发 2b：单独派发报告引用同步，并按盘上实测证据与实测报告哈希落账
  // -------------------------------------------------------------------------
  const reportSyncPrompt = [
    `已确认报告联动改模产出的新候选模型 ${nextPath}（sha256：${nextSha}），请仅同步报告引用与元数据（不修改 .xlsx 模型文件）：`,
    `同步更新 ${reportPath} 正文中的 model: 引用${syncClause}，使其指向新模型路径 ${nextPath} 与新哈希 ${nextSha}（JSON 元数据文件写入 {"path": "${nextPath}", "sha256": "${nextSha}"}），随后在 Bash 执行 \`sha256sum "${reportPath}"\` 并在返回 JSON 的 report_sha256 字段回传该 64 位实测哈希。`,
    `返回 JSON：files（含已改写报告路径${extraSyncPaths.length ? `与 ${extraSyncPaths.join('、')}` : ''}）、summary、report_sha256。`,
  ].join('\n')

  await _mSafeAgent(reportSyncPrompt, {
    agentType: 'general-purpose',
    label: '模型联动报告同步',
    phase: phaseLabel,
    schema: _MODEL_REV_REPORT_SYNC_SCHEMA,
  })
  const reportProbe = await _mProbeReportSyncOnDisk(
    reportPath,
    nextPath,
    nextSha,
    extraSyncPaths,
    W,
    phaseLabel,
    '核验报告同步落盘'
  )
  const reportSha256 = reportProbe.report_sha256
  if (!reportProbe.synced || !reportSha256) {
    _mPushUnique(failedStages, 'report_sync')
  }

  // -------------------------------------------------------------------------
  // 派发 3：单遍本轮范围检查（append kind="report_revision"，透传本轮有效 mode）；
  // 超时时按已确认新候选路径与本轮有效 mode 写降级账本
  // -------------------------------------------------------------------------
  const chkCmdParts = [
    `python3 .agents/skills/dalton-model/scripts/model_check.py check`,
    `--workspace "${W}"`,
    `--ticker "${T}"`,
    `--research-dir "${R}"`,
    `--candidate "${nextPath}"`,
    `--baseline "${currentModelPath}"`,
    `--fingerprint "${revFpPath}"`,
    `--coord-map "${coordMapPath}"`,
    `--workflow "${wfName}"`,
    `--mode "${effMode}"`,
    `--kind report_revision`,
    `--append-revision`,
  ]
  if (runId) chkCmdParts.push(`--run-id "${runId}"`)
  if (failedStages.length) chkCmdParts.push(`--failed-stages "${failedStages.join(',')}"`)
  chkCmdParts.push(`--enabled-stages "${revEnabledStages.join(',')}"`)

  const chkPrompt = [
    `对报告联动改模已落盘的新候选 ${nextPath}（sha256：${nextSha}）执行单遍本轮范围检查（不修改模型文件）。`,
    `在 Bash 运行：\`${chkCmdParts.join(' ')}\`（追加 kind="report_revision" 轮次记录，不计入 fix_rounds 两轮上限）。`,
    `核对生成的 ${checkMdPath}、${reviewPackPath}、${ledgerPath}（以及存在剩余问题时的 ${remPath}）。`,
    `按脚本 JSON 输出返回：files、summary、readable、final_status、model_sha256、actionable_count、actionable_issues、baseline_legacy_issues、missing_evidence_issues、not_applicable_issues、missing_required_sheets、remaining_issues_path、summary_10lines。`,
  ].join('\n')

  const chk = await _mSafeAgent(chkPrompt, {
    agentType: 'general-purpose',
    label: '模型联动修订检查',
    phase: phaseLabel,
    schema: _MODEL_CHECK_SCHEMA,
  })

  const chkLedgerOk = Boolean(chk && _mHasPath(chk.files, ledgerPath, W))
  const chkRemOk = Boolean(chk && _mHasPath(chk.files, remPath, W))
  const chkDeliverableConfirmed =
    Boolean(chk) &&
    chk.readable &&
    chk.final_status !== 'failed_unusable' &&
    chkLedgerOk &&
    (chk.final_status === 'pass' || chkRemOk)

  if (!chk || (chk.readable && chk.final_status !== 'failed_unusable' && !chkDeliverableConfirmed)) {
    _mPushUnique(failedStages, 'check')
    const fb = await writeFallbackLedger({
      workspaceDir: W,
      workspaceRoot: serverRun.workspaceRoot,
      ticker: T,
      researchDir: R,
      progressPath,
      workflow: wfName,
      mode: effMode,
      candidatePath: nextPath,
      baselinePath: currentModelPath,
      expectedModelSha: nextSha,
      kind: 'report_revision',
      failedStages,
      enabledStages: revEnabledStages,
      runId,
      reason: '报告联动改模检查超时或未确认账本落盘，已保留已落盘新候选并补写降级账本',
      phaseLabel,
    })
    if (!runId && fb.run_id) runId = fb.run_id
    const arts = currentArtifacts.filter((p) => {
      const n = _mNormPath(p, W)
      if (n === _mNormPath(checkMdPath, W)) return false
      if (!consMdOk && n === _mNormPath(consensusMdPath, W)) return false
      if (!consJsonOk && n === _mNormPath(consensusJsonPath, W)) return false
      return true
    })
    if (consMdOk) _mPushUnique(arts, consensusMdPath)
    if (consJsonOk) _mPushUnique(arts, consensusJsonPath)
    for (const a of fb.artifacts) _mPushUnique(arts, a)
    if (!fb.ok || fb.final_status === 'failed_unusable') {
      return {
        ok: false,
        changed: true,
        modelPath: nextPath,
        modelSha256: fb.model_sha256 || nextSha,
        reportSha256,
        status: 'failed_unusable',
        openIssues: [fb.reason || '报告联动改模检查超时且降级账本未确认落盘'],
        artifacts: arts,
        failedStages,
        remainingIssuesPath: fb.remaining_issues_path,
        runId,
      }
    }
    nextSha = fb.model_sha256 || nextSha
    return {
      ok: true,
      changed: true,
      modelPath: nextPath,
      modelSha256: nextSha,
      reportSha256,
      status: fb.final_status,
      openIssues: ['报告联动改模检查超时，已保留新候选并写入降级账本'],
      artifacts: arts,
      failedStages,
      remainingIssuesPath: fb.remaining_issues_path,
      runId,
    }
  }

  if (!chk.readable || chk.final_status === 'failed_unusable') {
    return {
      ok: false,
      changed: true,
      modelPath: null,
      modelSha256: null,
      reportSha256,
      status: 'failed_unusable',
      openIssues: [chk.summary || '报告联动改模产出的新候选模型不可读'],
      artifacts: currentArtifacts,
      failedStages: [...failedStages, 'check'],
      remainingIssuesPath: null,
      runId,
    }
  }

  const revChkSha = _mValidSha(chk.model_sha256)
  const revChkRunId = typeof chk.run_id === 'string' && chk.run_id.trim() ? chk.run_id.trim() : null
  const arts = currentArtifacts.filter((p) => {
    const n = _mNormPath(p, W)
    if (!consMdOk && n === _mNormPath(consensusMdPath, W)) return false
    if (!consJsonOk && n === _mNormPath(consensusJsonPath, W)) return false
    return true
  })
  if (chkLedgerOk) _mPushUnique(arts, ledgerPath)
  if (_mHasPath(chk.files, checkMdPath, W)) _mPushUnique(arts, checkMdPath)
  if (_mHasPath(chk.files, reviewPackPath, W)) _mPushUnique(arts, reviewPackPath)
  if (consMdOk) _mPushUnique(arts, consensusMdPath)
  if (consJsonOk) _mPushUnique(arts, consensusJsonPath)

  let st = failedStages.length > 0 && chk.final_status === 'pass' ? 'delivered_with_open_issues' : chk.final_status
  let rem = st === 'delivered_with_open_issues' ? (_mNormPath(chk.remaining_issues_path, W) || (chkRemOk ? remPath : null)) : null
  if (rem && _mHasPath(chk.files, rem, W)) _mPushUnique(arts, rem)

  // P1 报告联动改模历史数字核验版本衔接（§6.2 / §8.1）：
  // 仅在本次运行启用了 audit 能力时执行；
  // 逐轮从直接前轮继承已验证的 evidence_model_sha256 并绑定 coord_map；
  // 缺映射、指纹失败、触及历史格或前轮证据失效时补跑单遍 check_model_numbers，
  // 补核验或账本更新失败同步更新账本与返回状态。
  const revOpenIssues = Array.isArray(chk.actionable_issues) ? chk.actionable_issues.slice() : []
  if (auditEnabled && (st === 'pass' || st === 'delivered_with_open_issues')) {
    const histProbe = await _mCheckHistTouched(nextPath, coordMapPath, T, W, {
      researchDir: R,
      expectedCandidateSha: nextSha,
      prevCandidatePath: currentModelPath,
    })
    let reuseSucceeded = false
    if (histProbe && histProbe.ok && histProbe.can_reuse_audit && histProbe.prior_audit_sha) {
      const p1Reuse = await _mUpdateP1Ledger({
        workspaceDir: W,
        ticker: T,
        researchDir: R,
        candidatePath: nextPath,
        enabledStages: revEnabledStages,
        auditFailed: false,
        auditReusedSha: histProbe.prior_audit_sha,
        runId,
      })
      if (
        p1Reuse &&
        p1Reuse.ok &&
        !(Array.isArray(p1Reuse.failed_stages) && p1Reuse.failed_stages.includes('audit'))
      ) {
        reuseSucceeded = true
        if (p1Reuse.final_status === 'delivered_with_open_issues') {
          st = 'delivered_with_open_issues'
        }
        if (p1Reuse.remaining_issues_path) {
          rem = _mNormPath(p1Reuse.remaining_issues_path, W) || remPath
          _mPushUnique(arts, rem)
        }
      }
    }

    if (!reuseSucceeded) {
      const revFilingArg = revFilingPaths.length
        ? `, filing_paths=${JSON.stringify(revFilingPaths)}`
        : ''
      // Pass actual changed historical cell coordinates detected by adjacent-candidate probe directly
      // so re-audit never drops changed cells omitted from coord_map or older than recent windows.
      // When prior audit evidence was invalidated (rather than a scoped historical edit),
      // expand to full historical scope (mode="build", no coord_map narrowing).
      const probedChangedCells = Array.isArray(histProbe && histProbe.cells)
        ? histProbe.cells.filter((c) => typeof c === 'string' && c.trim() && !c.trim().startsWith('<'))
        : []
      const priorAuditInvalidated = Boolean(
        !histProbe || !histProbe.ok || !histProbe.prior_audit_sha || !histProbe.touched_historical
      )
      const expandScope = Boolean(priorAuditInvalidated || probedChangedCells.length === 0)
      const revAuditMode = expandScope ? 'build' : effMode
      const revCmArg = expandScope ? '' : `, coord_map_path="${coordMapPath}"`
      const revTargetCellsArg = probedChangedCells.length
        ? `, target_cells=${JSON.stringify(probedChangedCells)}`
        : ''
      const revAuditPrompt = [
        `报告联动改模触及历史实际值或前轮核验证据已失效，请对新候选 ${nextPath}（sha256：${nextSha}）补跑一次单遍历史披露数字核验（仅提示、不修改模型文件）：`,
        `调用服务端工具 \`check_model_numbers(model_path="${nextPath}", ticker="${T}", research_dir="${R}"${revCmArg}${revTargetCellsArg}, mode="${revAuditMode}"${revFilingArg})\`。`,
        `严格按工具返回 JSON 回传：files（含 ${auditJsonPath} 与 ${auditMdPath}）、summary、audit_json_path、audit_md_path、model_sha256、match_count、possible_mismatch_count、missing_evidence_count、possible_mismatch_items、missing_evidence_items。`,
      ].join('\n')
      const revAuditRes = await _mSafeAgent(revAuditPrompt, {
        agentType: 'general-purpose',
        label: '模型联动修订核验',
        phase: phaseLabel,
        schema: _MODEL_AUDIT_SCHEMA,
      })
      const revAuditSha = revAuditRes ? _mValidSha(revAuditRes.model_sha256) : null
      const revDiskAudit = await _mReadAuditReportOnDisk(R, nextSha, W)
      const revDiskChecked = Boolean(revDiskAudit && revDiskAudit.available)
      const revDiskValid = Boolean(revDiskChecked && revDiskAudit.ok && revDiskAudit.counts)
      const revAuditOk = Boolean(
        revAuditRes &&
        _mHasPath(revAuditRes.files, auditJsonPath, W) &&
        _mHasPath(revAuditRes.files, auditMdPath, W) &&
        (!nextSha || !revAuditSha || revAuditSha === nextSha) &&
        (!revDiskChecked || revDiskValid)
      )
      if (!revAuditOk) {
        _mPushUnique(failedStages, 'audit')
        st = 'delivered_with_open_issues'
        const p1RevFb = await _mUpdateP1Ledger({
          workspaceDir: W,
          ticker: T,
          researchDir: R,
          candidatePath: nextPath,
          enabledStages: revEnabledStages,
          auditFailed: true,
          runId,
        })
        if (p1RevFb && p1RevFb.ok) {
          rem = _mNormPath(p1RevFb.remaining_issues_path, W) || remPath
          _mPushUnique(arts, rem)
        } else {
          const fbAud = await writeFallbackLedger({
            workspaceDir: W,
            workspaceRoot: serverRun.workspaceRoot,
            ticker: T,
            researchDir: R,
            progressPath,
            workflow: wfName,
            mode: effMode,
            candidatePath: nextPath,
            baselinePath: currentModelPath,
            expectedModelSha: nextSha,
            kind: 'report_revision',
            failedStages,
            enabledStages: revEnabledStages,
            runId,
            reason: '报告联动改模补跑历史数字核验超时或失败，已保留新候选并补写降级账本',
            phaseLabel,
          })
          if (fbAud && fbAud.ok) {
            rem = fbAud.remaining_issues_path || remPath
            for (const a of fbAud.artifacts) _mPushUnique(arts, a)
          }
        }
      } else {
        _mPushUnique(arts, auditJsonPath)
        _mPushUnique(arts, auditMdPath)
        const effRevPmCnt = revDiskChecked && revDiskValid
          ? revDiskAudit.counts.POSSIBLE_MISMATCH
          : (typeof revAuditRes.possible_mismatch_count === 'number' ? revAuditRes.possible_mismatch_count : 0)
        const effRevPmItems = revDiskChecked && revDiskValid && Array.isArray(revDiskAudit.possible_mismatch_items) && revDiskAudit.possible_mismatch_items.length
          ? revDiskAudit.possible_mismatch_items
          : (Array.isArray(revAuditRes.possible_mismatch_items) ? revAuditRes.possible_mismatch_items : [])
        if (effRevPmCnt > 0) {
          st = 'delivered_with_open_issues'
          for (const pm of effRevPmItems) {
            _mPushUnique(revOpenIssues, `[历史数字核验待核对 POSSIBLE_MISMATCH] ${pm}`)
          }
        }
        const p1RevOk = await _mUpdateP1Ledger({
          workspaceDir: W,
          ticker: T,
          researchDir: R,
          candidatePath: nextPath,
          enabledStages: revEnabledStages,
          auditFailed: false,
          runId,
        })
        if (p1RevOk && p1RevOk.ok) {
          if (p1RevOk.final_status === 'delivered_with_open_issues') {
            st = 'delivered_with_open_issues'
          }
          if (Array.isArray(p1RevOk.failed_stages) && p1RevOk.failed_stages.includes('audit')) {
            _mPushUnique(failedStages, 'audit')
            st = 'delivered_with_open_issues'
          }
          if (p1RevOk.remaining_issues_path) {
            rem = _mNormPath(p1RevOk.remaining_issues_path, W) || remPath
            _mPushUnique(arts, rem)
          }
        } else {
          _mPushUnique(failedStages, 'p1_ledger')
          st = 'delivered_with_open_issues'
          const fbRevP1 = await writeFallbackLedger({
            workspaceDir: W,
            workspaceRoot: serverRun.workspaceRoot,
            ticker: T,
            researchDir: R,
            progressPath,
            workflow: wfName,
            mode: effMode,
            candidatePath: nextPath,
            baselinePath: currentModelPath,
            expectedModelSha: nextSha,
            kind: 'report_revision',
            failedStages,
            enabledStages: revEnabledStages,
            runId,
            reason: '报告联动改模补核验后账本更新失败，已补写降级账本',
            phaseLabel,
          })
          if (fbRevP1 && fbRevP1.ok) {
            rem = fbRevP1.remaining_issues_path || remPath
            for (const a of fbRevP1.artifacts) _mPushUnique(arts, a)
          }
        }
      }
    }
  }

  if (st === 'pass' || st === 'delivered_with_open_issues') {
    const revLedgerCheck = await _mVerifyTerminalLedgerOnDisk({
      workspaceDir: W,
      workspaceRoot: serverRun.workspaceRoot,
      ledgerPath,
      candidatePath: nextPath,
      expectedModelSha: nextSha,
      expectedRunId: runId,
      expectedStatus: st,
      remPath: rem || remPath,
      reportedRunId: revChkRunId,
      reportedModelSha: revChkSha,
    })
    if (!revLedgerCheck.ok) {
      return {
        ok: false,
        changed: true,
        modelPath: nextPath,
        modelSha256: revLedgerCheck.model_sha256 || nextSha,
        reportSha256,
        status: 'failed_unusable',
        openIssues: [revLedgerCheck.reason],
        artifacts: arts,
        failedStages: [...failedStages, 'check'],
        remainingIssuesPath: rem,
        runId,
      }
    }
    nextSha = revLedgerCheck.model_sha256 || nextSha
  } else {
    nextSha = nextSha || revChkSha
  }

  return {
    ok: st === 'pass' || st === 'delivered_with_open_issues',
    changed: true,
    modelPath: nextPath,
    modelSha256: nextSha,
    reportSha256,
    status: st,
    openIssues: revOpenIssues,
    artifacts: arts,
    failedStages,
    remainingIssuesPath: rem,
    runId,
  }
  } finally {
    const cleanupTargets = []
    if (nextPath) cleanupTargets.push(nextPath)
    if (plannedNextPath && plannedNextPath !== nextPath) cleanupTargets.push(plannedNextPath)
    for (const target of cleanupTargets) {
      await _mCleanupReceiptTempFiles(target, W, runId)
    }
  }
}
