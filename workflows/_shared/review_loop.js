// Shared in-run report review-loop skeleton:
// - Up to 2 revise -> re-review rounds after initial review (at most 3 reviews per run)
// - Runs round-2 language edit before the 3rd (last) review so a pass binds the final draft hash
// - Hands off to PM with ${R}/review-open-items.md when the 3rd review still does not pass

const MAX_IN_RUN_REVISE_ROUNDS = 2
const MAX_REVIEW_ROUNDS = 3
const REVIEW_ROUND1_RULE =
  '首轮审稿请一次列全所有 must_fix；后续轮次只核对上轮 must_fix 是否解决、只对新改动处提出新问题。'
const REVIEW_FOLLOWUP_RULE =
  '本轮复审只核对上一轮 must_fix 是否全部解决，并仅对新改动处提出新问题（不对未改动旧段落重新发散新增 must_fix）。'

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
    needLang2BeforeNextReview: () => total >= MAX_REVIEW_ROUNDS - 1,
    record: () => ++total,
  }
}

async function runPreReviewLang2(runLang2, shaOfFn, incomplete) {
  const res = await runLang2()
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
    `将以下审稿剩余问题清单写入 ${openItemsPath}（只写该文件，不修改报告草稿或其他文件）：\n\n` +
      `# 审稿剩余问题清单（交 PM 处理）\n\n` +
      `- 工作流：${workflowName}\n- 草稿：${draftPath}\n` +
      `- 本次运行终审轮数：${reviewRounds} / ${MAX_REVIEW_ROUNDS}（已达上限）\n` +
      `- 最后一轮审稿摘要：${summaryText}\n\n## 剩余未决问题（来自最后一轮 must_fix）\n\n${checklist}\n\n` +
      `写完后返回 JSON：files 固定为 ["${openItemsPath}"]，summary 简述写入条数。`,
    { agentType: 'dalton-evidence', label: '审稿未决清单', phase: phaseName, schema: _REVIEW_OPEN_ITEMS_SCHEMA }
  )
  const saved = written !== null && Array.isArray(written.files) && written.files.length > 0
  return { items, written, savedPath: saved ? openItemsPath : null }
}

function pmHandoffInstruction(savedPath, reviewRounds) {
  if (savedPath) {
    return (
      `终审已达上限（${reviewRounds}/${MAX_REVIEW_ROUNDS} 轮）仍未通过，已将剩余问题清单写入 ${savedPath} 并以交 PM 结束。` +
      `不要再续跑，向用户报告剩余问题（读取 ${savedPath} 并附在汇报中）。`
    )
  }
  return (
    `终审已达上限（${reviewRounds}/${MAX_REVIEW_ROUNDS} 轮）仍未通过，剩余问题清单写入失败，已直接在返回值 open_items 中附带剩余问题并以交 PM 结束。` +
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
  const done = (earlyReturn = null, passed = false) => ({
    review, finalReview, fix, rounds, currentSha, lang2Sha, lang2Done, reviewPassed: passed, earlyReturn,
  })
  const failStop = () => (typeof onLoopFailure === 'function' ? done(onLoopFailure(rounds, fix)) : null)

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

  finalReview = review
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
    if (!lang2Done && reviewTracker.needLang2BeforeNextReview()) {
      lang2Sha = await runPreReviewLang2(runLang2, shaOfFn, incomplete)
      if (lang2Sha === null) {
        const early = failStop()
        if (early) return early
        break
      }
      lang2Done = true
      currentSha = lang2Sha
    }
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

async function runFinalReviewCheck({
  runFinalReview, reviewTracker, completeReviewFn, verdictOfFn, incomplete,
  incompleteMsg = '终稿审稿结果未覆盖 1–9 项检查，按审稿失败处理', onHandoff, currentFinalReview,
}) {
  const finalCheck = await runFinalReview()
  if (finalCheck === null) {
    incomplete.push('终稿审稿失败')
    return { finalReview: currentFinalReview, reviewPassed: false, earlyReturn: null }
  }
  if (!completeReviewFn(finalCheck)) {
    incomplete.push(incompleteMsg)
    return { finalReview: null, reviewPassed: false, earlyReturn: null }
  }
  reviewTracker.record()
  const passed = verdictOfFn(finalCheck) === 'pass'
  if (!passed && reviewTracker.capReached()) {
    return { finalReview: finalCheck, reviewPassed: false, earlyReturn: await onHandoff(finalCheck) }
  }
  return { finalReview: finalCheck, reviewPassed: passed, earlyReturn: null }
}
