export const meta = {
  name: 'bullbear-doc',
  description: 'Dalton bull/bear v4.2 完整成稿：回报支线 + 主稿 + 格式检查 + 独立审稿',
}

/* DALTON_INCLUDE:_shared/review_loop.js */
/* DALTON_INCLUDE:_shared/branch_probe.js */

const W = args.workspace_dir || '.'
const T = args.ticker
const C = args.company || T
const D = args.as_of
const days = args.research_days || 92
const runDir = `${W}/research/${D}-bullbear`
const S = '.agents/skills/dalton-bullbear'
// A1 同类：SKILL 声明的 market（与可选的 revision_brief 文件路径）随 conv 进
// 每个子任务。
const pmAsks = []
if (args.pm_question) pmAsks.push(String(args.pm_question))
if (args.revision_brief) pmAsks.push(`本轮必须修正的事项见 ${args.revision_brief}（先读该文件）`)
const pmSection = pmAsks.length ? ` PM 的问题 / 本轮必须修正的事项：${pmAsks.join('；')}。` : ''
const conv = `先读 .agents/skills/dalton-conventions/SKILL.md 与 ${S}/SKILL.md、${S}/references/v42-structure.md；市场 ${args.market || 'US'}。${pmSection}`

const PREP_SCHEMA = {
  type: 'object',
  properties: {
    files: { type: 'array', items: { type: 'string', minLength: 1 } },
    summary: { type: 'string', minLength: 1 },
    gaps: { type: 'array', items: { type: 'string' } },
  },
  required: ['files', 'summary'],
}

const FILES_SCHEMA = {
  type: 'object',
  properties: {
    files: { type: 'array', items: { type: 'string', minLength: 1 } },
    summary: { type: 'string', minLength: 1 },
    sha256: { type: 'string', minLength: 64 },
    gaps: { type: 'array', items: { type: 'string' } },
  },
  required: ['files'],
}

const DRAFT_SCHEMA = {
  type: 'object',
  properties: {
    files: { type: 'array', items: { type: 'string', minLength: 1 } },
    summary: { type: 'string', minLength: 1 },
    warns: { type: 'number' },
    gaps: { type: 'array', items: { type: 'string' } },
  },
  required: ['files', 'summary'],
}

const FILES_DRAFT = { ...FILES_SCHEMA, required: ['files', 'sha256'] }
const FIXED_SCHEMA = {
  ...DRAFT_SCHEMA,
  properties: { ...DRAFT_SCHEMA.properties, sha256: { type: 'string', minLength: 64 } },
  required: ['files', 'summary', 'sha256'],
}
// B1 共用出口：缺失（含全部缺失）与核验失败都停在主稿之前，文案与审稿 block
// 一致，主线程补数后用原参数 resume 重跑（已完派发按 journal 复用）。
const RESUME_HINT = '用启动时的同一组参数 + resume=<.progress.json 里的 run_id> 重跑：label、prompt 哈希与产物哈希一致的已完派发会直接复用，缺失支线重新派发（其提示词已写明“若目标文件已存在，先读并核对，缺什么补什么”）'

phase('准备')
const prep = await agent(
  `${conv}
为 ${C}（${T}）准备 bull/bear 成稿的底稿，写到 ${runDir}/：
1) 跑 .agents/skills/dalton-financial-lenses/scripts/anchors.py 锁定市值与汇率 → ${runDir}/anchors.json；
2) 跑 ${S}/scripts/fincheck.py → ${runDir}/fincheck.md；
3) 取一致预期快照（存 ${W}/data/consensus/）+ 跑 ${S}/scripts/implied_model.py → ${runDir}/consensus.md；
4) 价格锚（收盘价、日期、来源）→ ${runDir}/price.md。
返回各文件路径与一句话摘要。`,
  { agentType: 'dalton-evidence', label: `${T} 准备`, phase: '准备', schema: PREP_SCHEMA }
)

phase('股东回报支线')
const ret =
  prep === null
    ? null
    : await agent(
        `${conv}
按 ${S}/references/return-branch.md 与 .agents/skills/dalton-financial-lenses/references/shareholder-return.md 写股东回报第一节（≤40 行）、附录（≤30 行）和 5 条摘要，
分母统一用 ${runDir}/anchors.json，评分必须用 .agents/skills/dalton-financial-lenses/scripts/return_score.py 计算。
输出 ${runDir}/return.md、${runDir}/return_appendix.md、${runDir}/return_summary.md。若目标文件已存在，先读并核对，缺什么补什么，不必推倒重写。`,
        { agentType: 'dalton-evidence', label: `${T} 股东回报`, phase: '股东回报支线', schema: FILES_SCHEMA }
      )

// B1：contract 把准备四件与股东回报三件都列为必交（min_bytes 见各项）。任一缺失
// （null、files 为空、或核验发现在盘缺失/过小，含全部缺失）都停在主稿之前，
// 出口与审稿 block 同一段文案。
const prepPaths = [
  [`${runDir}/anchors.json`, 50],
  [`${runDir}/fincheck.md`, 100],
  [`${runDir}/consensus.md`, 100],
  [`${runDir}/price.md`, 50],
]
const retPaths = [
  [`${runDir}/return.md`, 100],
  [`${runDir}/return_appendix.md`, 50],
  [`${runDir}/return_summary.md`, 50],
]
const gateBranches = [
  ['准备', prep, prepPaths],
  ['股东回报', ret, retPaths],
]
const gateMissing = gateBranches
  .filter(([, v]) => branchArtifacts(v).length === 0)
  .map(([name]) => name)
const toProbe = gateBranches
  .filter(([name]) => !gateMissing.includes(name))
  .flatMap(([, , ps]) => ps)
if (toProbe.length) {
  const byPath = new Map(gateBranches.flatMap(([name, , ps]) => ps.map(([p]) => [p, name])))
  const probe = await probeBranchFiles(toProbe, '股东回报支线')
  if (probe === null) {
    return {
      ok: false,
      blocked: '支线核验子任务失败，无法确认支线产物在盘',
      incomplete: [
        '支线核验子任务失败（无法确认产物文件存在且非空），已停在主稿之前；请重试或补数后用启动时的同一组参数 + resume=<.progress.json 里的 run_id> 重跑',
      ],
      resume_hint: '用启动时的同一组参数 + resume=<.progress.json 里的 run_id> 重跑：label、prompt 哈希与产物哈希一致的已完派发会直接复用，失败支线重新派发',
    }
  }
  for (const entry of probe) {
    if (!entry.endsWith('|missing')) continue
    const name = byPath.get(entry.slice(0, -'|missing'.length))
    if (name && !gateMissing.includes(name)) gateMissing.push(name)
  }
}
if (gateMissing.length) {
  const absent = gateBranches
    .filter(([name]) => gateMissing.includes(name))
    .flatMap(([, , ps]) => ps.map(([p]) => p))
    .join('、')
  return {
    ok: false,
    blocked: `关键支线缺失：${gateMissing.join('、')}（${absent} 不存在、为空或过小）`,
    incomplete: [
      `关键支线缺失：${gateMissing.join('、')}，已停在主稿之前；补齐缺失产物后用启动时的同一组参数 + resume=<.progress.json 里的 run_id> 重跑，label、prompt 哈希与产物哈希一致的已完派发会直接复用`,
    ],
    resume_hint: RESUME_HINT,
  }
}

phase('主稿')
const main = await agent(
  `${conv}
写 ${C}（${T}）Bull/Bear Discussion 主稿到 ${runDir}/main.md，严格按 v4.2 结构（${S}/references/v42-structure.md 与 ${S}/references/ai-revenue-rules.md）。
研究窗口 ${days} 天（截至 ${D}）。股东回报只引用 ${runDir}/return_summary.md，预留 <!-- INSERT:return --> 与 <!-- INSERT:return_appendix --> 占位，不自行重算。
${args.prior_draft ? `上一版：${args.prior_draft}，“我的判断”有变化要写明原因。` : ''}
必须检索：/* DALTON_CAP:sales_notes|tmtb|funda_ai */研究库（/* DALTON_CAP:sales_notes */dalton_sales_notes、/* /DALTON_CAP *//* DALTON_CAP:tmtb */dalton_tmtb、/* /DALTON_CAP *//* DALTON_CAP:funda_ai */dalton_funda_ai/* /DALTON_CAP */）、/* /DALTON_CAP *//* DALTON_CAP:company_wiki */公司 Wiki（dalton_company_wiki，只读）、/* /DALTON_CAP *//* DALTON_CAP:alphaengine */AlphaEngine（/* DALTON_CAP:batch4_connectors */dalton_alphaengine.search_library，/* /DALTON_CAP */foreign_report、sell_side_comment、meeting_minutes 分开搜）、/* /DALTON_CAP *//* DALTON_CAP:guidepoint */Guidepoint（dalton_guidepoint.search_library 英文检索，原话 ≤20 英文词）、/* /DALTON_CAP */最新 filing 与电话会。/* DALTON_CAP:wechat_mp */可按需补充检索公众号文章库（dalton_wechat_mp），引用与来源口径见 .agents/skills/dalton-conventions/references/evidence-and-sources.md。/* /DALTON_CAP */
写完跑 python ${S}/scripts/bb_check.py ${runDir}/main.md，直到 0 WARN。`,
  { agentType: 'general-purpose', label: `${T} 主稿`, phase: '主稿', schema: DRAFT_SCHEMA }
)

phase('合并与审稿')
const merged =
  main === null
    ? null
    : await agent(
        `合并 ${runDir}/main.md 与回报支线文件（把 ${runDir}/return.md 插到 <!-- INSERT:return -->，把 ${runDir}/return_appendix.md 插到 <!-- INSERT:return_appendix -->）→ ${W}/drafts/${D}-bullbear.md，跑 python ${S}/scripts/bb_check.py ${W}/drafts/${D}-bullbear.md 到 0 WARN，计算并返回 ${W}/drafts/${D}-bullbear.md 的 sha256。`,
        { agentType: 'general-purpose', label: `${T} 合并`, phase: '合并与审稿', schema: FILES_DRAFT }
      )

const mergedSha = merged === null ? null : shaOf(merged)
const mergedOk = merged !== null && mergedSha !== null

// 第 1 轮语言审查：合并成稿之后、第一次独立审稿之前（改稿会换哈希，必须先改再送审）。
const draftPath = `${W}/drafts/${D}-bullbear.md`
phase('语言审查')
const lang1 = !mergedOk ? null : await runDraftLang1(draftPath, FILES_DRAFT, '', '，保留 <!-- INSERT:… --> 结构')
const lang1Sha = lang1 === null ? null : shaOf(lang1)
const lang1Failed = mergedOk && lang1Sha === null
const reviewedSha = lang1Sha || mergedSha
const incomplete = []
const reviewTracker = createReviewTracker()
const openItemsPath = `${runDir}/review-open-items.md`
const runLang2 = (sha) =>
  runDraftLang2(draftPath, sha, '修订', FIXED_SCHEMA, `重跑 python ${S}/scripts/bb_check.py ${draftPath} 确认 0 WARN`, '，保留 <!-- INSERT:… --> 结构')
const handoffToPm = async (lastReview, currentRounds, fixResult, initReview = lastReview) => ({
  ...(await buildPmHandoff({
    openItemsPath,
    workflowName: 'bullbear-doc',
    draftPath,
    reviewTracker,
    review: lastReview,
    rounds: currentRounds,
    phaseName: '修订',
    verdictOfFn: verdictOf,
    incomplete,
  })),
  draft: draftPath,
  review_summary: lastReview && lastReview.summary,
  fixed: fixResult && fixResult.summary,
  failed: [prep, ret, main, merged, initReview].map((x) => x === null),
  incomplete,
})
const blockResumeHint =
  '修订成稿后用启动时的同一组参数 + resume=<.progress.json 里的 run_id> 重跑：label、prompt 哈希与产物哈希一致的已完派发（准备、股东回报支线等）会直接复用，主稿及之后的阶段重新派发'

const reviewExpectedFiles = [draftPath, `${runDir}/fincheck.md`, `${runDir}/consensus.md`]
const reviewFilesHint = JSON.stringify(reviewExpectedFiles)

const loop = await runReviewLoop({
  draftOk: mergedOk,
  initialSha: reviewedSha,
  reviewTracker,
  runInitialReview: (sha) =>
    agent(
      `审阅 ${draftPath}（被审草稿 sha256：${
        sha || '未知'
      }；支线材料在 ${runDir}/，只读不改任何文件）。重点：每个 Debate 的“我的判断”是否有明确立场、改判条件是否可观察；§2 是否把价格走势当共识；§4 修正分层是否能回指一致预期快照。${REVIEW_ROUND1_RULE}按 dalton-reviewer 规范输出 JSON（\`files\` 必须声明实际检查的全部文件 \`${reviewFilesHint}\`；verdict ∈ pass/revise/block；items 逐项覆盖 1–9 项检查）。`,
      { agentType: 'dalton-reviewer', label: `${T} 审稿`, phase: '合并与审稿', schema: VERDICT, reviewDraft: draftPath }
    ),
  onInitialBlock: (rev) => ({
    ok: false,
    blocked: rev.summary || '审稿 block',
    draft: `${W}/drafts/${D}-bullbear.md`,
    review_rounds: reviewTracker.count(),
    failed: [prep, ret, main, merged, rev].map((x) => x === null),
    incomplete,
    resume_hint: blockResumeHint,
  }),
  onEnterLoop: () => phase('修订'),
  runRevision: async (r, lastRev, sha) => {
    const res = await agent(
      `先核对 ${W}/drafts/${D}-bullbear.md 的 sha256 是否仍为 ${sha || '当前记录值'}（不一致说明审稿后被改动，先标注再修订）。然后按审稿意见做第 ${r} 轮修订 ${W}/drafts/${D}-bullbear.md：\`must_fix\`（必改项）全改，\`nice_to_have\`（可选改进项）能改就改，不新增未核实数字；修完再跑 python ${S}/scripts/bb_check.py ${W}/drafts/${D}-bullbear.md 确认 0 WARN。审稿意见如下：\n${JSON.stringify(
        lastRev
      )}\n返回改动清单与剩余 \`nice_to_have\`。`,
      { agentType: 'general-purpose', label: `${T} 修订 ${r}`, phase: '修订', schema: FIXED_SCHEMA }
    )
    const fixedSha = res === null ? null : shaOf(res)
    if (fixedSha === null) {
      incomplete.push(`第 ${r} 轮修订失败（修订结果或其 sha256 缺失/非法），未复审`)
      return { fix: res, stop: true }
    }
    return { fix: res, sha: fixedSha }
  },
  runLang2,
  runReReview: (r, lastRev, sha) =>
    agent(
      `复审（第 ${r} 轮修订后）：审阅 ${W}/drafts/${D}-bullbear.md（被审草稿 sha256：${sha}；支线材料在 ${runDir}/，只读不改任何文件）。${REVIEW_FOLLOWUP_RULE}重点核对上一轮 must_fix 是否全部解决、bb_check 是否仍 0 WARN。按 dalton-reviewer 规范输出 JSON（\`files\` 必须声明实际检查的全部文件 \`${reviewFilesHint}\`；verdict ∈ pass/revise/block；items 逐项覆盖 1–9 项检查）。上一轮审稿意见：\n${JSON.stringify(
        lastRev
      )}`,
      { agentType: 'dalton-reviewer', label: `${T} 复审 ${r}`, phase: '修订', schema: VERDICT, reviewDraft: draftPath }
    ),
  onReReviewBlock: (reRev, r) => ({
    ok: false,
    blocked: reRev.summary || '复审 block',
    draft: draftPath,
    review_rounds: reviewTracker.count(),
    revise_rounds: r,
    failed: [prep, ret, main, merged, reRev].map((x) => x === null),
    incomplete,
    resume_hint: blockResumeHint,
  }),
  onHandoff: (lastRev, r, f) => handoffToPm(lastRev, r, f),
  completeReviewFn: (r) => completeReview(r, reviewExpectedFiles),
  verdictOfFn: verdictOf,
  shaOfFn: shaOf,
  incomplete,
  incompleteReviewMsg: '审稿结果未覆盖 1–9 项检查或未完整声明检查文件，按审稿失败处理',
  incompleteReReviewMsg: (r) =>
    `第 ${r} 轮复审结果未覆盖 1–9 项检查或未完整声明检查文件，按复审失败处理`,
})
if (loop.earlyReturn !== null) return loop.earlyReturn
const { review, lang2Done } = loop
let { fix: fixed, rounds, finalReview, currentSha, lang2Sha, reviewPassed } = loop

// 笔记两轮：一次写完、不再改的准备/支线/主稿笔记同样审两轮——第 1 轮审完按清单改，
// 第 2 轮复核（改动过的文件再补一次 round=2 确认，绑定终态哈希）。main.md 与
// return*.md 的内容已并入正式稿，档案副本仍按规则各自两轮。
const notesReview =
  !mergedOk || !reviewPassed
    ? null
    : await runNotesLangReview(
        [`${runDir}/fincheck.md`, `${runDir}/consensus.md`, `${runDir}/price.md`, `${runDir}/return.md`, `${runDir}/return_appendix.md`, `${runDir}/return_summary.md`, `${runDir}/main.md`],
        draftPath,
        '修订',
        PREP_SCHEMA,
        { extra: '，保留 <!-- INSERT:… --> 结构' }
      )
if (mergedOk && reviewPassed && notesReview === null) {
  incomplete.push('笔记语言审查失败（准备/支线/主稿笔记未完成两轮语言审查）')
}

// 第 2 轮语言审查：若首审直接通过（尚未润色），在此执行一次；
// 改了稿且未达 3 轮上限时补一次终稿审稿（若 revise 则进入正常修订分支）。
const preLang2Sha = currentSha
const lang2 = !mergedOk || !reviewPassed || lang2Done ? null : await runLang2(currentSha)
if (!lang2Done) lang2Sha = lang2 === null ? null : shaOf(lang2)
if (mergedOk && reviewPassed && lang2Sha === null) {
  incomplete.push('语言审查第 2 轮失败（结果或其 sha256 缺失/非法），未做终稿语言修改')
  reviewPassed = false
} else if (mergedOk && reviewPassed && !lang2Done && lang2Sha !== preLang2Sha && !reviewTracker.capReached()) {
  currentSha = lang2Sha
  const finalRes = await loop.runFinalReviewCheck({
    runFinalReview: () =>
      agent(
        `终稿审稿（语言修改后）：审阅 ${draftPath}（被审草稿 sha256：${lang2Sha}；支线材料在 ${runDir}/，只读不改任何文件）。${REVIEW_FOLLOWUP_RULE}重点：语言修改未动事实与数字，bb_check 仍 0 WARN，上一轮 must_fix 仍全部解决。按 dalton-reviewer 规范输出 JSON（\`files\` 必须声明实际检查的全部文件 \`${reviewFilesHint}\`；verdict ∈ pass/revise/block；items 逐项覆盖 1–9 项检查）。`,
        { agentType: 'dalton-reviewer', label: '终稿审稿', phase: '修订', schema: VERDICT, reviewDraft: draftPath }
      ),
    currentSha: lang2Sha,
    incompleteMsg: '终稿审稿结果未覆盖 1–9 项检查或未完整声明检查文件，按审稿失败处理',
  })
  if (finalRes.earlyReturn !== null) return finalRes.earlyReturn
  finalReview = finalRes.finalReview
  fixed = finalRes.fix
  rounds = finalRes.rounds
  currentSha = finalRes.currentSha
  if ('lang2Sha' in finalRes) lang2Sha = finalRes.lang2Sha
  reviewPassed = finalRes.reviewPassed
}

if (prep === null) incomplete.push('准备阶段失败')
if (ret === null && prep !== null) incomplete.push('股东回报支线失败')
if (main === null) incomplete.push('主稿失败')
if (!mergedOk && main !== null) incomplete.push('合并失败（草稿或其 sha256 缺失/非法）')
if (review === null && mergedOk) incomplete.push('审稿失败')
if (lang1Failed) incomplete.push('语言审查第 1 轮失败（结果或其 sha256 缺失/非法），未按清单修改')
if (!reviewPassed && !incomplete.length) incomplete.push('审稿未最终通过（无 pass 记录）')

phase('产物核验')
const deliverables = [
  `${runDir}/anchors.json`,
  `${runDir}/fincheck.md`,
  `${runDir}/fincheck.md.language.json`,
  `${runDir}/consensus.md`,
  `${runDir}/consensus.md.language.json`,
  `${runDir}/price.md`,
  `${runDir}/price.md.language.json`,
  `${runDir}/return.md`,
  `${runDir}/return.md.language.json`,
  `${runDir}/return_appendix.md`,
  `${runDir}/return_appendix.md.language.json`,
  `${runDir}/return_summary.md`,
  `${runDir}/return_summary.md.language.json`,
  `${runDir}/main.md`,
  `${runDir}/main.md.language.json`,
  `${W}/drafts/${D}-bullbear.md`,
  `${W}/drafts/${D}-bullbear.md.language.json`,
]
await verifyDeliverables(deliverables, mergedOk, incomplete)

return {
  ok: mergedOk && reviewPassed && incomplete.length === 0,
  draft: `${W}/drafts/${D}-bullbear.md`,
  review_verdict: finalReview ? verdictOf(finalReview) : null,
  review_summary: finalReview && finalReview.summary,
  review_rounds: reviewTracker.count(),
  language_done: mergedOk && lang1Sha !== null && lang2Sha !== null,
  revise_rounds: rounds,
  fixed: fixed && fixed.summary,
  failed: [prep, ret, main, merged, review].map((x) => x === null),
  incomplete,
}
