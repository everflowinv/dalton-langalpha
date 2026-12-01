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

function createReviewTracker(priorRounds) {
  const prior = Number.isInteger(priorRounds) && priorRounds >= 0 ? priorRounds : 0
  let total = prior
  return {
    count: () => total,
    capReached: () => total >= MAX_REVIEW_ROUNDS,
    needLang2BeforeReview: (rounds, forceFresh = false) =>
      total >= MAX_REVIEW_ROUNDS - 1 &&
      (Boolean(forceFresh) || rounds >= MAX_IN_RUN_REVISE_ROUNDS || total > prior),
    consume: (reply) => {
      if (!reply || typeof reply !== 'object') return reply
      if (Number.isInteger(reply.__review_rounds) && reply.__review_rounds >= 0) {
        total = reply.__review_rounds
      }
      if ('__review_rounds' in reply) {
        const clean = { ...reply }
        delete clean.__review_rounds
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
