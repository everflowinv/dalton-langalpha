// Shared report review-loop controls:
// - Up to 2 revise -> re-review rounds within a single run
// - Cumulative cap of 3 review rounds across resumes (loaded from args.__prior_review_rounds)
// - PM handoff with ${R}/review-open-items.md when round 3 still does not pass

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

function normRelPath(p) {
  return typeof p === 'string' ? p.trim().replace(/\\/g, '/').replace(/^(\.\/)+/, '') : ''
}

function resumedRoundOffset(label) {
  if (typeof label !== 'string') return 0
  const m = label.match(/复审\s*(\d+)/)
  if (!m) return 0
  const n = Number(m[1])
  return Number.isInteger(n) && n >= 0 ? n : 0
}

function findPriorDraftReview(argsObj, draftPath, currentDraftSha) {
  if (!argsObj || typeof argsObj !== 'object') return null
  const map = argsObj.__prior_draft_reviews
  if (!map || typeof map !== 'object') return null
  const entry = map[normRelPath(draftPath)]
  if (!entry || typeof entry !== 'object') return null
  const sha =
    typeof entry.draft_sha256 === 'string' && /^[0-9a-f]{64}$/.test(entry.draft_sha256)
      ? entry.draft_sha256
      : null
  if (!sha || !entry.review || typeof entry.review !== 'object') return null
  if (
    typeof currentDraftSha === 'string' &&
    /^[0-9a-f]{64}$/.test(currentDraftSha) &&
    currentDraftSha !== sha &&
    Array.isArray(entry.known_shas) &&
    !entry.known_shas.includes(currentDraftSha)
  ) {
    return null
  }
  return entry
}

function createReviewTracker(priorRounds) {
  const prior = Number.isInteger(priorRounds) && priorRounds >= 0 ? priorRounds : 0
  let total = prior
  let lastDraftSha = null
  let lastReviewLabel = null
  return {
    count: () => total,
    capReached: () => total >= MAX_REVIEW_ROUNDS,
    lastDraftSha: () => lastDraftSha,
    lastReviewLabel: () => lastReviewLabel,
    needLang2BeforeFreshReview: () => total >= MAX_REVIEW_ROUNDS - 1,
    consume: (reply) => {
      if (!reply || typeof reply !== 'object') return reply
      if (Number.isInteger(reply.__review_rounds) && reply.__review_rounds >= 0) {
        total = reply.__review_rounds
      }
      if (typeof reply.__draft_sha256 === 'string' && /^[0-9a-f]{64}$/.test(reply.__draft_sha256)) {
        lastDraftSha = reply.__draft_sha256
      }
      if (typeof reply.__review_label === 'string' && reply.__review_label) {
        lastReviewLabel = reply.__review_label
      }
      if ('__review_rounds' in reply || '__draft_sha256' in reply || '__review_label' in reply) {
        const clean = { ...reply }
        delete clean.__review_rounds
        delete clean.__draft_sha256
        delete clean.__review_label
        return clean
      }
      return reply
    },
  }
}

async function runPreReviewLang2(runLang2, shaOf, incomplete) {
  const res = await runLang2()
  const sha = res === null ? null : shaOf(res)
  if (sha === null) {
    incomplete.push('语言审查第 2 轮失败（结果或其 sha256 缺失/非法），未做终稿语言修改')
    return null
  }
  return sha
}

// Shared review-loop entry across all 5 workflows:
// 1. On resume, first recognize the latest valid review bound to the current
//    draft's SHA-256. If it is `pass`, skip cap/PM-handoff and go straight to
//    wrap-up; if `revise`, continue revising with its must_fix; if `block`,
//    handle block immediately.
// 2. Only when the current draft has no prior valid review do we dispatch a
//    fresh review (after cap check). If this fresh review is round 3 (the last
//    allowed round), run 语言审查 2 first so round 3 binds the final polished
//    draft hash.
async function enterReviewLoop({
  argsObj,
  draftPath,
  draftOk,
  initialSha,
  reviewTracker,
  runLang2,
  runInitialReview,
  completeReviewFn,
  verdictOfFn,
  shaOfFn,
  incomplete,
  incompleteReviewMsg = '审稿结果未覆盖 1–9 项检查，按审稿失败处理',
}) {
  let lang2Sha = null
  let lang2Done = false
  let currentSha = initialSha
  let review = null
  let rounds = 0
  let preReviewLang2Failed = false

  if (!draftOk) {
    return {
      review: null,
      currentSha,
      lang2Sha,
      lang2Done,
      rounds,
      preReviewLang2Failed,
      priorDraftReview: null,
    }
  }

  const priorDraftReview = findPriorDraftReview(argsObj, draftPath, initialSha)
  const hasValidPriorReview = Boolean(
    priorDraftReview &&
      completeReviewFn(priorDraftReview.review) &&
      ['pass', 'revise', 'block'].includes(verdictOfFn(priorDraftReview.review))
  )

  if (hasValidPriorReview) {
    currentSha = priorDraftReview.draft_sha256
    const replayedRaw = await runInitialReview(currentSha)
    if (replayedRaw !== null && completeReviewFn(replayedRaw)) {
      review = reviewTracker.consume(replayedRaw)
      currentSha = reviewTracker.lastDraftSha() || currentSha
      rounds = resumedRoundOffset(reviewTracker.lastReviewLabel() || priorDraftReview.label)
    } else if (replayedRaw === null) {
      review = priorDraftReview.review
      rounds = resumedRoundOffset(priorDraftReview.label)
    } else {
      incomplete.push(incompleteReviewMsg)
      review = null
    }
    return {
      review,
      currentSha,
      lang2Sha,
      lang2Done,
      rounds,
      preReviewLang2Failed,
      priorDraftReview,
    }
  }

  if (reviewTracker.capReached()) {
    incomplete.push(`终审已达上限（累计 ${reviewTracker.count()}/${MAX_REVIEW_ROUNDS} 轮），当前草稿无有效审稿记录`)
    return {
      review: null,
      currentSha,
      lang2Sha,
      lang2Done,
      rounds,
      preReviewLang2Failed,
      priorDraftReview: null,
    }
  }

  if (reviewTracker.needLang2BeforeFreshReview()) {
    lang2Sha = await runPreReviewLang2(runLang2, shaOfFn, incomplete)
    if (lang2Sha === null) {
      preReviewLang2Failed = true
      return {
        review: null,
        currentSha,
        lang2Sha,
        lang2Done,
        rounds,
        preReviewLang2Failed,
        priorDraftReview: null,
      }
    }
    lang2Done = true
    currentSha = lang2Sha
  }

  const raw = await runInitialReview(currentSha)
  if (raw !== null && !completeReviewFn(raw)) {
    incomplete.push(incompleteReviewMsg)
    review = null
  } else if (raw !== null) {
    review = reviewTracker.consume(raw)
    currentSha = reviewTracker.lastDraftSha() || currentSha
    rounds = resumedRoundOffset(reviewTracker.lastReviewLabel())
  }

  return {
    review,
    currentSha,
    lang2Sha,
    lang2Done,
    rounds,
    preReviewLang2Failed,
    priorDraftReview: null,
  }
}

function extractReviewOpenItems(review) {
  if (!review || typeof review !== 'object') return []
  const out = []
  if (Array.isArray(review.must_fix)) {
    for (const item of review.must_fix) {
      if (typeof item === 'string' && item.trim()) out.push(item.trim())
    }
  }
  if (out.length === 0 && Array.isArray(review.items)) {
    for (const it of review.items) {
      if (it && typeof it === 'object' && it.result === 'revise') {
        const reason = typeof it.reason === 'string' && it.reason.trim() ? it.reason.trim() : '未通过'
        out.push(`检查项 ${it.check}：${reason}`)
      }
    }
  }
  if (out.length === 0 && typeof review.summary === 'string' && review.summary.trim()) {
    out.push(review.summary.trim())
  }
  return out
}

async function writeReviewOpenItems({
  openItemsPath,
  workflowName,
  draftPath,
  reviewRounds,
  review,
  phaseName,
}) {
  const items = extractReviewOpenItems(review)
  const summaryText =
    review && typeof review.summary === 'string' && review.summary.trim()
      ? review.summary.trim()
      : '审稿未通过'
  const checklist = items.length
    ? items.map((x, idx) => `${idx + 1}. [ ] ${x}`).join('\n')
    : `1. [ ] ${summaryText}`
  const written = await agent(
    `将以下审稿剩余问题清单写入 ${openItemsPath}（只写该文件，不修改报告草稿或其他文件）：\n\n` +
      `# 审稿剩余问题清单（交 PM 处理）\n\n` +
      `- 工作流：${workflowName}\n` +
      `- 草稿：${draftPath}\n` +
      `- 累计终审轮数：${reviewRounds} / ${MAX_REVIEW_ROUNDS}（已达上限）\n` +
      `- 最后一轮审稿摘要：${summaryText}\n\n` +
      `## 剩余未决问题（来自最后一轮 must_fix）\n\n` +
      `${checklist}\n\n` +
      `写完后返回 JSON：files 固定为 ["${openItemsPath}"]，summary 简述写入条数。`,
    {
      agentType: 'dalton-evidence',
      label: '审稿未决清单',
      phase: phaseName,
      schema: _REVIEW_OPEN_ITEMS_SCHEMA,
    }
  )
  const saved = written !== null && Array.isArray(written.files) && written.files.length > 0
  return { items, written, savedPath: saved ? openItemsPath : null }
}

function pmHandoffInstruction(savedPath, reviewRounds) {
  if (savedPath) {
    return (
      `终审已达上限（累计 ${reviewRounds}/${MAX_REVIEW_ROUNDS} 轮）仍未通过，已将剩余问题清单写入 ${savedPath} 并以交 PM 结束。` +
      `不要再续跑，向用户报告剩余问题（读取 ${savedPath} 并附在汇报中）。`
    )
  }
  return (
    `终审已达上限（累计 ${reviewRounds}/${MAX_REVIEW_ROUNDS} 轮）仍未通过，剩余问题清单写入失败，已直接在返回值 open_items 中附带剩余问题并以交 PM 结束。` +
    `不要再续跑，按返回值 open_items 向用户报告剩余问题。`
  )
}
