// Shared in-run report review-loop skeleton:
// - Up to 2 revise -> re-review rounds after initial review (at most 3 reviews per run)
// - Runs round-2 language edit after each revision before re-review so every pass binds the final polished draft hash
// - If initial review passes and post-pass language edit modifies the draft, a revise on the 2nd review enters the same revision loop (still capped at 3 reviews)
// - Hands off to PM with ${R}/review-open-items.md when the 3rd review still does not pass

const _STR = { type: 'string', minLength: 1 }
const _STR_ARR = { type: 'array', items: _STR }
const _OPT_ARR = { type: 'array', items: { type: 'string' } }
const OUT = {
  type: 'object',
  properties: { files: _STR_ARR, summary: _STR, sha256: { type: 'string', minLength: 64 }, gaps: _OPT_ARR },
  required: ['files', 'summary'],
}
const VERDICT = {
  type: 'object',
  properties: {
    files: _STR_ARR,
    verdict: { type: 'string', enum: ['pass', 'revise', 'block'] },
    summary: _STR,
    must_fix: _STR_ARR,
    nice_to_have: _OPT_ARR,
    items: { type: 'array', items: { type: 'object' } },
  },
  required: ['files', 'verdict', 'summary', 'items'],
}
const HASH = { type: 'object', properties: { files: _STR_ARR }, required: ['files'] }
const SHA_RE = /^[0-9a-f]{64}$/

const stripDotSlash = (p) => (typeof p === 'string' ? p.replace(/^\.\//, '') : '')
const verdictOf = (r) =>
  r && typeof r === 'object' && r.verdict === 'pass' && Array.isArray(r.must_fix) && r.must_fix.length
    ? 'revise'
    : r && typeof r === 'object' ? r.verdict : null
const completeReview = (r, expectedFiles = [], matchFilesFn = null) => {
  if (!r || typeof r !== 'object') return false
  const has = typeof matchFilesFn === 'function' ? matchFilesFn : (fs, t) => fs.some((rf) => stripDotSlash(rf) === stripDotSlash(t))
  if (!Array.isArray(r.files) || expectedFiles.some((f) => !has(r.files, f))) return false
  const done = new Set()
  for (const it of Array.isArray(r.items) ? r.items : []) {
    if (it && typeof it === 'object' && Number.isInteger(it.check) && it.check >= 1 && it.check <= 9 && (it.result === 'pass' || it.result === 'revise')) {
      done.add(it.check)
    }
  }
  return done.size === 9
}
const shaOf = (r) => (r && typeof r === 'object' && typeof r.sha256 === 'string' && SHA_RE.test(r.sha256) ? r.sha256 : null)

async function verifyDeliverables(files, shouldRun, incomplete, strictList = false, reportNull = true) {
  const check = !shouldRun
    ? null
    : await agent(
        `只读核验以下文件是否存在并计算 sha256（仅用 bash 的 test -e 与 sha256sum 读取，保持文件不变）${strictList ? '，返回条目须与下方清单完全一一对应' : ''}：\n${files.map((p) => '- ' + p).join('\n')}\n返回 files 字符串数组：存在的文件写 “<路径>|<sha256>”，缺失的文件只写 “<路径>”。`,
        { agentType: 'dalton-evidence', label: '产物核验', phase: '产物核验', schema: HASH, checkFiles: false }
      )
  const exp = new Set(files)
  const got = new Set()
  for (const e of check && Array.isArray(check.files) ? check.files : []) {
    const i = e.indexOf('|')
    const p = i > 0 ? e.slice(0, i) : ''
    if (!p || !SHA_RE.test(e.slice(i + 1)) || !exp.has(p)) {
      incomplete.push(`产物核验返回无效条目：${e}`)
      continue
    }
    got.add(p)
  }
  for (const p of files) if (!got.has(p)) incomplete.push(`产物缺失或未报哈希：${p}`)
  if (reportNull && check === null && shouldRun) incomplete.push('产物核验子任务失败')
  return check
}

const _langAgent = (p, label, phase, schema) => agent(p, { agentType: 'general-purpose', label, phase, schema })
const _langRule = (ex = '') =>
  `（只改语言表达，保持事实、数字、术语、引用编号与判断强度原样${ex}；工具报错则保持原稿并在 summary 里原样汇报错误）`
const runDraftLang1 = (draftPath, schema, postCmd = '', extra = '') =>
  _langAgent(
    `对 ${draftPath} 做第 1 轮语言审查：调用工具 check_language(draft_path="${draftPath}", round=1)，读 ${draftPath}.language.md 问题清单，按清单逐条修改 ${draftPath}${_langRule(extra)}。${postCmd ? `改完${postCmd}，并` : '改完'}返回 ${draftPath} 的 sha256。`,
    '语言审查 1', '语言审查', schema
  )
const runDraftLang2 = (draftPath, sha, phaseName, schema, postCmd = '', extra = '') =>
  _langAgent(
    `对 ${draftPath}${sha ? `（当前草稿 sha256：${sha}）` : ''} 做第 2 轮语言审查：调用工具 check_language(draft_path="${draftPath}", round=2)，读 ${draftPath}.language.md 问题清单，按清单逐条修改 ${draftPath}${_langRule(extra)}。若本轮有改动，再调用一次 check_language(draft_path="${draftPath}", round=2) 复核（记录追加在同一 .language.json）${postCmd ? `，并${postCmd}` : ''}。返回 ${draftPath} 的最终 sha256。`,
    '语言审查 2', phaseName, schema
  )
const runNotesLangReview = (noteFiles, draftPath, phaseName, schema, opts = {}) => {
  const pre = opts.skipChecked ? '每个文件先检查 <文件>.language.json 是否已有绑定当前文件 sha256 的 round=2 记录，已有则跳过；否则依次：' : '每个文件依次：'
  const excl = opts.excludeNote || 'json/xlsx 等机器文件、bg_data/、data/、lenses_work/、model_dump/ 下的文件、知识层渲染文件与 .audit/.annotated/.language 附属文件均跳过'
  return _langAgent(
    `对本次运行产出、给人读的 .md 笔记逐一做两轮语言审查（规则见 .agents/skills/dalton-language/SKILL.md）。${pre}1) 调用工具 check_language(draft_path="<文件>", round=1)，读 <文件>.language.md 问题清单并按清单修改${_langRule(opts.extra)}；2) 调用工具 check_language(draft_path="<文件>", round=2) 复核；若第 1 轮按清单改过该文件，改完后再调用一次 check_language(draft_path="<文件>", round=2) 确认（记录追加在同一 .language.json）。\n文件清单：\n${noteFiles.map((p) => `- ${p}`).join('\n')}\n清单之外本次运行写的其他给人读的 .md 笔记一并同法处理；报告正文 ${draftPath} 跳过（正文由送审前的正文语言步骤处理），${excl}。返回处理过的文件列表与摘要。`,
    '笔记语言审查', phaseName, schema
  )
}

const MAX_IN_RUN_REVISE_ROUNDS = 2
const MAX_REVIEW_ROUNDS = 3
const REVIEW_ROUND1_RULE =
  '首轮审稿请一次列全所有 must_fix（必改项）；后续轮次只核对上一轮 must_fix 是否全部解决，并只对新改动处提出新问题。'
const REVIEW_FOLLOWUP_RULE =
  '本轮复审只核对上一轮 must_fix（必改项）是否全部解决，并只对新改动处提出新问题。'

const _REVIEW_OPEN_ITEMS_SCHEMA = {
  type: 'object',
  properties: {
    files: { type: 'array', items: { type: 'string', minLength: 1 } },
    summary: { type: 'string', minLength: 1 },
  },
  required: ['files', 'summary'],
}

function createReviewTracker() {
  let total = 0
  return {
    count: () => total,
    capReached: () => total >= MAX_REVIEW_ROUNDS,
    record: () => ++total,
  }
}

async function runPreReviewLang2(runLang2, shaOfFn, incomplete, currentSha) {
  const res = await runLang2(currentSha)
  const sha = res === null ? null : shaOfFn(res)
  if (sha === null) incomplete.push('语言审查第 2 轮失败（结果或其 sha256 缺失/非法），未做终稿语言修改')
  return sha
}

function extractReviewOpenItems(review) {
  if (!review || typeof review !== 'object') return []
  const out = []
  if (Array.isArray(review.must_fix)) {
    for (const item of review.must_fix) {
      if (typeof item === 'string' && item.trim()) out.push(item.trim())
    }
  }
  if (!out.length && Array.isArray(review.items)) {
    for (const it of review.items) {
      if (it && typeof it === 'object' && it.result === 'revise') {
        const reason = typeof it.reason === 'string' && it.reason.trim() ? it.reason.trim() : '未通过'
        out.push(`检查项 ${it.check}：${reason}`)
      }
    }
  }
  if (!out.length && typeof review.summary === 'string' && review.summary.trim()) {
    out.push(review.summary.trim())
  }
  return out
}

async function writeReviewOpenItems({ openItemsPath, workflowName, draftPath, reviewRounds, review, phaseName }) {
  const items = extractReviewOpenItems(review)
  const summaryText =
    review && typeof review.summary === 'string' && review.summary.trim() ? review.summary.trim() : '审稿未通过'
  const checklist = items.length ? items.map((x, i) => `${i + 1}. [ ] ${x}`).join('\n') : `1. [ ] ${summaryText}`
  const written = await agent(
    `将以下审稿剩余问题清单写入 ${openItemsPath}（仅写入该文件，保持报告草稿和其他文件不变）：\n\n` +
      `# 审稿剩余问题清单（交 PM 处理）\n\n` +
      `- 工作流：${workflowName}\n- 草稿：${draftPath}\n` +
      `- 本次运行终审轮数：${reviewRounds} / ${MAX_REVIEW_ROUNDS}（已达上限）\n` +
      `- 最后一轮审稿摘要：${summaryText}\n\n## 剩余问题（来自最后一轮必改项 must_fix）\n\n${checklist}\n\n` +
      `写完后返回 JSON：files 固定为 ["${openItemsPath}"]，summary 简述写入条数。`,
    { agentType: 'dalton-evidence', label: '审稿未决清单', phase: phaseName, schema: _REVIEW_OPEN_ITEMS_SCHEMA }
  )
  const saved = written !== null && Array.isArray(written.files) && written.files.length > 0
  return { items, written, savedPath: saved ? openItemsPath : null }
}

function pmHandoffInstruction(savedPath, reviewRounds) {
  if (savedPath) {
    return (
      `终审已达上限（${reviewRounds}/${MAX_REVIEW_ROUNDS} 轮）仍未通过，已将剩余问题清单写入 ${savedPath}，剩余问题待 PM 处理。` +
      `不要再续跑，向用户报告剩余问题（读取 ${savedPath} 并附在汇报中）。`
    )
  }
  return (
    `终审已达上限（${reviewRounds}/${MAX_REVIEW_ROUNDS} 轮）仍未通过，剩余问题清单写入失败，已在返回值 open_items 中附带剩余问题，剩余问题待 PM 处理。` +
    `不要再续跑，按返回值 open_items 向用户报告剩余问题。`
  )
}

async function buildPmHandoff({
  openItemsPath, workflowName, draftPath, reviewTracker, review, rounds, phaseName, verdictOfFn, incomplete,
}) {
  const reviewRounds = reviewTracker.count()
  const { items, savedPath } = await writeReviewOpenItems({
    openItemsPath, workflowName, draftPath, reviewRounds, review, phaseName,
  })
  const instruction = pmHandoffInstruction(savedPath, reviewRounds)
  if (savedPath === null) incomplete.push(`写入剩余问题清单 ${openItemsPath} 失败`)
  incomplete.push(instruction)
  log(instruction)
  return {
    ok: false,
    handoff_to_pm: true,
    do_not_resume: true,
    review_done: review !== null,
    review_verdict: review && verdictOfFn(review),
    review_rounds: reviewRounds,
    revise_rounds: rounds,
    review_open_items: savedPath,
    open_items: items,
    next_action: '不要再续跑，向用户报告剩余问题',
    pm_instruction: instruction,
  }
}

async function runRevisionRounds({
  initialFinalReview, initialSha, initialRounds = 0, initialFix = null,
  reviewTracker, runRevision, runLang2, runReReview, onReReviewBlock, onHandoff, onLoopFailure,
  completeReviewFn, verdictOfFn, shaOfFn, incomplete,
  reReviewFailSuffix = '',
  incompleteReReviewMsg = (r) => `第 ${r} 轮复审结果未覆盖 1–9 项检查，按复审失败处理${reReviewFailSuffix}`,
}) {
  let finalReview = initialFinalReview
  let currentSha = initialSha
  let rounds = initialRounds
  let fix = initialFix
  let lang2Sha = null
  let lang2Done = false
  const done = (earlyReturn = null, passed = false) => ({
    finalReview, fix, rounds, currentSha, lang2Sha, lang2Done, reviewPassed: passed, earlyReturn,
  })
  const failStop = () => (typeof onLoopFailure === 'function' ? done(onLoopFailure(rounds, fix)) : null)

  while (
    finalReview &&
    verdictOfFn(finalReview) === 'revise' &&
    rounds < MAX_IN_RUN_REVISE_ROUNDS &&
    !reviewTracker.capReached()
  ) {
    rounds += 1
    const revRes = await runRevision(rounds, finalReview, currentSha)
    if (revRes && 'fix' in revRes) fix = revRes.fix
    if (revRes && revRes.earlyReturn !== undefined) return done(revRes.earlyReturn)
    if (!revRes || revRes.stop || !revRes.sha) {
      const early = failStop()
      if (early) return early
      break
    }
    currentSha = revRes.sha
    lang2Sha = await runPreReviewLang2(runLang2, shaOfFn, incomplete, currentSha)
    if (lang2Sha === null) {
      const early = failStop()
      if (early) return early
      break
    }
    lang2Done = true
    currentSha = lang2Sha
    const reReview = await runReReview(rounds, finalReview, currentSha)
    if (reReview === null) {
      incomplete.push(`第 ${rounds} 轮复审失败${reReviewFailSuffix}`)
      const early = failStop()
      if (early) return early
      break
    }
    if (!completeReviewFn(reReview)) {
      incomplete.push(incompleteReReviewMsg(rounds))
      const early = failStop()
      if (early) return early
      break
    }
    reviewTracker.record()
    if (verdictOfFn(reReview) === 'block') {
      finalReview = reReview
      if (reviewTracker.capReached()) return done(await onHandoff(reReview, rounds, fix))
      incomplete.push(`复审 block：${reReview.summary || '存在不可修订级问题'}${reReviewFailSuffix}`)
      return done(onReReviewBlock(reReview, rounds, fix))
    }
    finalReview = reReview
  }

  const reviewPassed = finalReview !== null && verdictOfFn(finalReview) === 'pass'
  if (!reviewPassed && finalReview !== null && verdictOfFn(finalReview) === 'revise' && reviewTracker.capReached()) {
    return done(await onHandoff(finalReview, rounds, fix))
  }
  return done(null, reviewPassed)
}

async function runReviewLoop({
  draftOk, initialSha, reviewTracker, runInitialReview, onInitialBlock, onEnterLoop,
  runRevision, runLang2, runReReview, onReReviewBlock, onHandoff, onLoopFailure,
  completeReviewFn, verdictOfFn, shaOfFn, incomplete,
  incompleteReviewMsg = '审稿结果未覆盖 1–9 项检查，按审稿失败处理',
  reReviewFailSuffix = '',
  incompleteReReviewMsg = (r) => `第 ${r} 轮复审结果未覆盖 1–9 项检查，按复审失败处理${reReviewFailSuffix}`,
}) {
  let currentSha = initialSha
  let review = null
  let finalReview = null
  let fix = null
  let rounds = 0
  let lang2Sha = null
  let lang2Done = false
  const makeFinalCheck = () => (opts) =>
    runFinalReviewCheck({
      reviewTracker,
      runRevision,
      runLang2,
      runReReview,
      onReReviewBlock,
      onHandoff,
      onLoopFailure,
      completeReviewFn,
      verdictOfFn,
      shaOfFn,
      incomplete,
      reReviewFailSuffix,
      incompleteReReviewMsg,
      rounds,
      fix,
      currentFinalReview: finalReview,
      ...opts,
    })
  const done = (earlyReturn = null, passed = false) => ({
    review,
    finalReview,
    fix,
    rounds,
    currentSha,
    lang2Sha,
    lang2Done,
    reviewPassed: passed,
    earlyReturn,
    runFinalReviewCheck: makeFinalCheck(),
  })

  if (!draftOk) return done()

  const raw = await runInitialReview(currentSha)
  if (raw !== null && !completeReviewFn(raw)) {
    incomplete.push(incompleteReviewMsg)
  } else if (raw !== null) {
    review = raw
    reviewTracker.record()
  }
  if (review && verdictOfFn(review) === 'block') {
    incomplete.push(`审稿 block：${review.summary || '存在不可修订级问题'}`)
    finalReview = review
    return done(onInitialBlock(review))
  }
  if (typeof onEnterLoop === 'function') onEnterLoop()

  const revLoop = await runRevisionRounds({
    initialFinalReview: review,
    initialSha: currentSha,
    initialRounds: 0,
    initialFix: null,
    reviewTracker,
    runRevision,
    runLang2,
    runReReview,
    onReReviewBlock,
    onHandoff,
    onLoopFailure,
    completeReviewFn,
    verdictOfFn,
    shaOfFn,
    incomplete,
    reReviewFailSuffix,
    incompleteReReviewMsg,
  })
  finalReview = revLoop.finalReview
  fix = revLoop.fix
  rounds = revLoop.rounds
  currentSha = revLoop.currentSha
  lang2Sha = revLoop.lang2Sha
  lang2Done = revLoop.lang2Done
  return done(revLoop.earlyReturn, revLoop.reviewPassed)
}

async function runFinalReviewCheck({
  runFinalReview, currentSha = null, rounds = 0, fix = null, reviewTracker,
  runRevision, runLang2, runReReview, onReReviewBlock, onHandoff, onLoopFailure,
  completeReviewFn, verdictOfFn, shaOfFn, incomplete,
  incompleteMsg = '终稿审稿结果未覆盖 1–9 项检查，按审稿失败处理',
  reReviewFailSuffix = '',
  incompleteReReviewMsg = (r) => `第 ${r} 轮复审结果未覆盖 1–9 项检查，按复审失败处理${reReviewFailSuffix}`,
  currentFinalReview,
}) {
  const finalCheck = await runFinalReview()
  if (finalCheck === null) {
    incomplete.push('终稿审稿失败')
    return { finalReview: currentFinalReview, fix, rounds, currentSha, reviewPassed: false, earlyReturn: null }
  }
  if (!completeReviewFn(finalCheck)) {
    incomplete.push(incompleteMsg)
    return { finalReview: null, fix, rounds, currentSha, reviewPassed: false, earlyReturn: null }
  }
  reviewTracker.record()
  const verdict = verdictOfFn(finalCheck)
  if (verdict === 'pass') {
    return { finalReview: finalCheck, fix, rounds, currentSha, reviewPassed: true, earlyReturn: null }
  }
  if (verdict === 'block') {
    if (reviewTracker.capReached()) {
      return {
        finalReview: finalCheck,
        fix,
        rounds,
        currentSha,
        reviewPassed: false,
        earlyReturn: await onHandoff(finalCheck, rounds, fix),
      }
    }
    incomplete.push(`终稿审稿 block：${finalCheck.summary || '存在不可修订级问题'}${reReviewFailSuffix}`)
    return {
      finalReview: finalCheck,
      fix,
      rounds,
      currentSha,
      reviewPassed: false,
      earlyReturn: typeof onReReviewBlock === 'function' ? onReReviewBlock(finalCheck, rounds, fix) : null,
    }
  }
  if (verdict === 'revise' && !reviewTracker.capReached() && typeof runRevision === 'function') {
    return await runRevisionRounds({
      initialFinalReview: finalCheck,
      initialSha: currentSha,
      initialRounds: rounds,
      initialFix: fix,
      reviewTracker,
      runRevision,
      runLang2,
      runReReview,
      onReReviewBlock,
      onHandoff,
      onLoopFailure,
      completeReviewFn,
      verdictOfFn,
      shaOfFn,
      incomplete,
      reReviewFailSuffix,
      incompleteReReviewMsg,
    })
  }
  if (reviewTracker.capReached()) {
    return {
      finalReview: finalCheck,
      fix,
      rounds,
      currentSha,
      reviewPassed: false,
      earlyReturn: await onHandoff(finalCheck, rounds, fix),
    }
  }
  return { finalReview: finalCheck, fix, rounds, currentSha, reviewPassed: false, earlyReturn: null }
}

// 收尾段（5 个出稿工作流共用）：首审直接通过、尚未润色时在此做第 2 轮语言审查；
// 改了稿且未达 3 轮上限时补一次终稿审稿（revise 则进入正常修订分支）。
// runFinalReview(sha) 收到语言修改后的草稿哈希。beforeFinalReview（可选）在语言审查成功后、终稿审稿前运行，返回 null 继续，
// 或返回 { earlyReturn } / { reviewPassed: false } 合入结果。
async function runClosingReview({
  ok, loop, state, runLang2, runFinalReview, beforeFinalReview = null, reviewTracker, incomplete,
}) {
  const s = { ...state, earlyReturn: null }
  const preLang2Sha = s.currentSha
  const lang2 = !ok || !s.reviewPassed || loop.lang2Done ? null : await runLang2(s.currentSha)
  if (!loop.lang2Done) s.lang2Sha = lang2 === null ? null : shaOf(lang2)
  if (!ok || !s.reviewPassed) return s
  if (s.lang2Sha === null) {
    incomplete.push('语言审查第 2 轮失败（结果或其 sha256 缺失/非法），未做终稿语言修改')
    s.reviewPassed = false
    return s
  }
  s.currentSha = s.lang2Sha
  if (typeof beforeFinalReview === 'function') {
    const pre = await beforeFinalReview()
    if (pre) Object.assign(s, pre)
    if (s.earlyReturn !== null || !s.reviewPassed) return s
  }
  if (loop.lang2Done || s.lang2Sha === preLang2Sha || reviewTracker.capReached()) return s
  const finalRes = await loop.runFinalReviewCheck({
    runFinalReview: () => runFinalReview(s.lang2Sha),
    currentSha: s.lang2Sha,
    incompleteMsg: '终稿审稿结果未覆盖 1–9 项检查或未完整声明检查文件，按审稿失败处理',
  })
  if (finalRes.earlyReturn !== null) {
    s.earlyReturn = finalRes.earlyReturn
    return s
  }
  s.finalReview = finalRes.finalReview
  s.fix = finalRes.fix
  s.rounds = finalRes.rounds
  s.currentSha = finalRes.currentSha
  if ('lang2Sha' in finalRes) s.lang2Sha = finalRes.lang2Sha
  s.reviewPassed = finalRes.reviewPassed
  return s
}
