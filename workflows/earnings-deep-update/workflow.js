export const meta = {
  name: 'earnings-deep-update',
  description: 'Dalton 财报深度链：八节点评 ∥ 模型更新流水线 → thesis 校准 + 前瞻对账 → 审稿与共享改模 → 知识层修订草案',
}

/* DALTON_INCLUDE:_shared/modeling_stages.js */
/* DALTON_INCLUDE:_shared/review_loop.js */

const { ticker: T, company: C, quarter: Q, workspace_dir: W } = args
const D = args.release_date
const R = `${W}/research/${D}-deep-${Q}`
const hasModelPath = typeof args.model_path === 'string' && args.model_path.trim().length > 0
const progressFileName = hasModelPath ? '.progress.json' : '.progress.no-model.json'
const progressPath = args.progress_path || `${R}/${progressFileName}`
const S = '.agents/skills/dalton-earnings-deep'
const base = `先读 .agents/skills/dalton-conventions/SKILL.md 与 ${S}/SKILL.md；${C || T}（${T}）${Q}，发布日 ${D}。快讯稿在 ${W}/research/ 或 ${W}/drafts/ 下 flash-${Q}。`
const DRAFT_OUT = { ...OUT, required: ['files', 'summary', 'sha256'] }
const normPath = (p) => _mNormPath(p, W)
const hasArtifact = (list, target) => _mHasPath(list, target, W)

// 模型已含本季实际值时，启动方 model_path 传 null、current_model_path 传当前模型：跳过模型更新，只读引用它写点评与对账。
const currentModel =
  !hasModelPath && typeof args.current_model_path === 'string' && args.current_model_path.trim()
    ? normPath(args.current_model_path.trim())
    : null

phase('深度点评与模型')
const [report, modelResult] = await parallel([
  () =>
    agent(
      `${base} 按 ${S}/templates/deep.md（首个二级标题为「## 摘要」，后接「业绩与指引」「投资逻辑的验证」「赔率与行动」「跟踪」、按需「附注」及文末「引用」，对账与校准的逐条表格留内部文件、不在正文展开；改判条件只在「跟踪」完整列一次，「赔率与行动」和「摘要」只写决定行动的那一个条件；成稿后通读全文，同一缺口、同一限定、同一改判条件只保留最合适的一处）与 ${S}/references/eight-sections.md${
        args.sector_overlay === 'hardware' ? ` 与 ${S}/references/hardware-overlay.md` : ''
      } 写深度点评到 ${W}/drafts/${D}-deep-${Q}.md；价格反应用 python ${S}/scripts/price_reaction.py；卖方窗口为发布到发布后 3 个交易日。${
        currentModel ? `本方模型 ${currentModel} 已含本季实际值（只读）。` : ''
      }返回成稿路径与 sha256。`,
      { agentType: 'general-purpose', label: '八节点评', phase: '深度点评与模型', schema: DRAFT_OUT }
    ),
  () =>
    runModelingPipeline({
      workspaceDir: W,
      ticker: T,
      company: C || T,
      researchDir: R,
      progressPath,
      workflow: 'earnings-deep-update',
      mode: 'update',
      modelPath: args.model_path || null,
      expectedBaselineSha256: args.expected_baseline_sha256 || null,
      consensusThresholds: args.consensus_thresholds || null,
      quarter: Q,
      asOf: D,
      phaseLabel: '深度点评与模型',
      emitPhases: false,
      skipIfNoModel: true,
      deepNotes: true,
      contextNote: base,
    }),
])

let modelStatus = modelResult ? modelResult.status : args.model_path ? 'failed_unusable' : 'skipped_no_model'
let modelPath = modelResult && modelResult.candidate_path ? normPath(modelResult.candidate_path) : null
let modelSha = (modelResult && modelResult.model_sha256) || null
let modelRunId = (modelResult && modelResult.run_id) || null
let modelConsensusPath = (modelResult && modelResult.consensus_path) || null
let modelFailedStages = modelResult && Array.isArray(modelResult.failed_stages) ? modelResult.failed_stages.slice() : []
let modelArtifacts = modelResult && Array.isArray(modelResult.artifacts) ? modelResult.artifacts.slice() : []
let hasMapping = hasArtifact(modelArtifacts, `${R}/mapping.md`)
let hasModelDelta = hasArtifact(modelArtifacts, `${R}/model-delta.md`)
let modelCheckPath = hasArtifact(modelArtifacts, `${R}/model_dump/model-check.md`) ? `${R}/model_dump/model-check.md` : null
let remainingIssuesPath =
  modelStatus === 'delivered_with_open_issues'
    ? (modelResult && modelResult.remaining_issues_path) || `${R}/model_dump/remaining-issues.md`
    : null
const modelVerificationPath = args.model_path ? `${R}/model_dump/model-verification.json` : null
if (currentModel) modelStatus = 'skipped_up_to_date'
// models 登记与模型待办按三种情况写：更新支线跑了 / 没有模型 / 模型已含本季实际值。
const modelsClause =
  modelStatus === 'skipped_no_model'
    ? `models 不登记（本工作区还没有本方模型），模型方面在 \`agenda_ops\` 中只追加一条待办 \`{"op": "append_item", "path": "/open_questions", "value": {"question": "【模型】补建模型，含 ${Q} 实际值", "why": "${D} 财报深度链运行时没有本方模型", "value": "medium", "urgency": "this_week", "origin": "analyst", "owner": "analyst", "status": "open"}}\`（data/agenda.json 已有同一季度的这条待办时沿用那一条、不再追加）`
    : modelStatus === 'skipped_up_to_date'
      ? `跳过 models 登记与模型待办（本方模型 ${currentModel} 已含 ${Q} 实际值，本次跳过模型更新）`
      : `\`updates\` 同时覆盖 models（按 .agents/skills/dalton-model/SKILL.md 登记新模型版本与关键输出单元格；若模型未产出可读的新模型文件则写“模型未更新”并在 \`agenda_ops\` 排入人工跟进待办）`

// 第 1 轮语言审查：八节点评写完之后、校准与第一次独立审稿之前（改稿会换哈希，必须先改再送审）。
const reportPath = `${W}/drafts/${D}-deep-${Q}.md`
phase('语言审查')
const reportSha0 = report === null ? null : shaOf(report)
const lang1 = reportSha0 === null ? null : await runDraftLang1(reportPath, DRAFT_OUT)
const lang1Sha = lang1 === null ? null : shaOf(lang1)
const lang1Failed = reportSha0 !== null && lang1Sha === null
const reportSha = lang1Sha || reportSha0
const reportOk = report !== null && reportSha !== null
let currentSha = reportSha

phase('校准与对账')
const calib =
  report === null
    ? null
    : await agent(
        `${base} 按 ${S}/references/calibration.md：
1) ${
          args.preview_predictions
            ? `用 python ${S}/scripts/reconcile.py 对 ${args.preview_predictions} 逐条对账，输出 ${R}/reconcile.md，并把对账计数写成 ${R}/reconcile.json（{"wrong": <错数>, "partial": <部分数>}）；`
            : `本次财报前无 predictions.json，跳过前瞻对账：仍要生成 ${R}/reconcile.md（写明跳过原因）与 ${R}/reconcile.json（{"wrong": 0, "partial": 0}）；`
        }
2) 按第二节的财报后校准规则，对 ${W}/thesis.md 每个支柱给信号与状态，写 ${R}/thesis-calibration.md；
3) 更新指引兑现记录：本季实际 vs 上季给的指引，判断管理层指引风格是否延续，写 ${R}/management-delta.md；
4) 把 ${R}/reconcile.md、${R}/thesis-calibration.md、${R}/management-delta.md 的结论各用一两句话写进 ${reportPath} 正文「投资逻辑的验证」节（逐条表格留在内部文件），改完返回 ${reportPath} 新的 sha256。
材料：${W}/drafts/${D}-deep-${Q}.md${hasModelDelta ? `，${R}/model-delta.md` : ''}${
          modelPath ? `；最终模型 ${modelPath}（只读）` : currentModel ? `；本方模型 ${currentModel}（已含本季实际值，只读）` : ''
        }。`,
        { agentType: 'general-purpose', label: '校准与对账', phase: '校准与对账', schema: DRAFT_OUT }
      )
const calibSha = shaOf(calib)
if (calibSha !== null) currentSha = calibSha

phase('审稿')
const incomplete = []
const reviewTracker = createReviewTracker()
const openItemsPath = `${R}/review-open-items.md`
const runLang2 = (sha) => runDraftLang2(reportPath, sha, '审稿', DRAFT_OUT)

// 所有提前返回的出口都经过 finish：直接读取当前流水线与账本终态。
const finish = (extra = {}) => ({
  ok: false,
  report: report && reportPath,
  model_delta: hasModelDelta ? `${R}/model-delta.md` : null,
  model_file: modelPath,
  model_status: modelStatus,
  model_verification: modelVerificationPath,
  model_check: modelCheckPath,
  remaining_issues: remainingIssuesPath,
  reconcile: calib && `${R}/reconcile.md`,
  review_rounds: reviewTracker.count(),
  revise_rounds: 0,
  incomplete,
  ...extra,
})

const handoffToPm = async (lastReview, currentRounds) =>
  finish(
    await buildPmHandoff({
      openItemsPath,
      workflowName: 'earnings-deep-update',
      draftPath: reportPath,
      reviewTracker,
      review: lastReview,
      rounds: currentRounds,
      phaseName: '审稿',
      verdictOfFn: verdictOf,
      incomplete,
    })
  )

const blockResumeHint = `修订报告后用启动时的同一组参数 + resume=<${progressFileName} 里的 run_id> 重跑：label、prompt 哈希与产物哈希一致的已完派发会直接复用，修订之后的阶段重新派发`

const runRevision = async (rounds, finalReview, revSha) => {
  if (modelPath !== null) {
    const revModel = await reviseModelForReport({
      workspaceDir: W,
      ticker: T,
      researchDir: R,
      progressPath,
      workflow: 'earnings-deep-update',
      mode: 'update',
      currentModelPath: modelPath,
      currentModelSha256: modelSha,
      currentStatus: modelStatus,
      currentArtifacts: modelArtifacts,
      consensusPath: modelConsensusPath,
      consensusThresholds: args.consensus_thresholds || null,
      priorFailedStages: modelFailedStages,
      runId: modelRunId,
      reportPath,
      reviewFeedback: finalReview,
      extraSyncPaths: hasModelDelta ? [`${R}/model-delta.md`] : [],
      phaseLabel: '审稿',
    })
    modelPath = revModel.modelPath || modelPath
    modelSha = revModel.modelSha256 || modelSha
    modelStatus = revModel.status
    modelRunId = revModel.runId || modelRunId
    modelFailedStages = Array.isArray(revModel.failedStages) ? revModel.failedStages.slice() : modelFailedStages
    modelArtifacts = Array.isArray(revModel.artifacts) ? revModel.artifacts : modelArtifacts
    if (revModel.reportSha256) revSha = revModel.reportSha256
    modelCheckPath = hasArtifact(modelArtifacts, `${R}/model_dump/model-check.md`)
      ? `${R}/model_dump/model-check.md`
      : null
    remainingIssuesPath =
      modelStatus === 'delivered_with_open_issues'
        ? revModel.remainingIssuesPath || `${R}/model_dump/remaining-issues.md`
        : null
    if (revModel.ok === false || modelStatus === 'failed_unusable' || !modelPath) {
      incomplete.push(`第 ${rounds} 轮报告联动改模未能维持可读候选模型，未复审，流程终止`)
      return { earlyReturn: finish({ revise_rounds: rounds }) }
    }
  }
  const existingModelReports = []
  if (modelCheckPath) existingModelReports.push(modelCheckPath)
  if (hasArtifact(modelArtifacts, `${R}/model_dump/consensus-diff.md`)) {
    existingModelReports.push(`${R}/model_dump/consensus-diff.md`)
  }
  if (remainingIssuesPath) existingModelReports.push(remainingIssuesPath)
  const modelRefClause = modelPath
    ? `当前最终模型为 ${modelPath}${modelSha ? `（sha256：${modelSha}）` : ''}（已由共享改模入口更新，此处不再改写 .xlsx；若报告正文${hasModelDelta ? `或 ${R}/model-delta.md ` : ''}引用模型，请核对已指向 ${modelPath}${existingModelReports.length ? `，可参考 ${existingModelReports.join('、')}` : ''}）。`
    : ''
  const fixed = await agent(
    `先核对 ${reportPath} 的 sha256 是否与审稿前（${
      revSha || '成稿记录值'
    }）一致；按审稿意见做第 ${rounds} 轮修订（必改项 must_fix 全改，不新增未核实数字；修订后通读全文，同一缺口、同一限定、同一改判条件只保留最合适的一处），并核对 ${R}/reconcile.md、${R}/thesis-calibration.md、${R}/management-delta.md 的结论是否已各用一两句话准确写进正文「投资逻辑的验证」节（如有缺漏或偏差一并修正，逐条表格留在内部文件），改完返回新 sha256。${modelRefClause}审稿意见：\n${JSON.stringify(
      finalReview
    )}`,
    { agentType: 'general-purpose', label: `修订 ${rounds}`, phase: '审稿', schema: DRAFT_OUT }
  )
  const fixedSha = shaOf(fixed)
  if (fixedSha === null) {
    incomplete.push(`第 ${rounds} 轮修订失败（修订结果或其 sha256 缺失/非法），未复审，流程终止`)
    return { earlyReturn: finish({ revise_rounds: rounds }) }
  }
  return { fix: fixed, sha: fixedSha }
}

const reviewExpectedFiles = () => [
  reportPath,
  `${R}/reconcile.md`,
  `${R}/thesis-calibration.md`,
  `${R}/management-delta.md`,
  ...(modelPath ? [modelPath] : []),
]

const loop = await runReviewLoop({
  draftOk: calibSha !== null,
  initialSha: currentSha,
  reviewTracker,
  runInitialReview: (sha) =>
    agent(
      `审阅 ${reportPath}（被审草稿 sha256：${
        sha || '未知'
      }）及 ${R}/ 下的对账与校准文件${modelPath ? `、最终模型 ${modelPath}` : ''}（只读不改任何文件）。重点：超预期/低于预期（beat/miss）口径；摘要与各节是否有独立判断；核心论点（thesis）信号是否被价格走势替代；对账是否回避了错判；核对正文「投资逻辑的验证」节是否已各用一两句话准确写入 reconcile.md、thesis-calibration.md、management-delta.md 的结论（逐条表格留在内部文件）。${REVIEW_ROUND1_RULE}按 dalton-reviewer 规范输出 JSON（\`files\` 必须声明实际检查的全部文件 \`${JSON.stringify(reviewExpectedFiles())}\`；verdict ∈ pass/revise/block；items 逐项覆盖 1–9 项检查）。`,
      { agentType: 'dalton-reviewer', label: '审稿', phase: '审稿', schema: VERDICT, reviewDraft: reportPath }
    ),
  onInitialBlock: (rev) =>
    finish({
      blocked: rev.summary || '审稿 block',
      resume_hint: blockResumeHint,
    }),
  runRevision,
  runLang2,
  runReReview: (r, lastRev, sha) =>
    agent(
      `复审（第 ${r} 轮修订后）：审阅 ${reportPath}（被审草稿 sha256：${
        sha
      }）及 ${R}/ 下的对账与校准文件${
        modelPath ? `、最终模型 ${modelPath}` : ''
      }（只读不改任何文件）。${REVIEW_FOLLOWUP_RULE}按 dalton-reviewer 规范输出 JSON（\`files\` 必须声明实际检查的全部文件 \`${JSON.stringify(reviewExpectedFiles())}\`；verdict ∈ pass/revise/block；items 逐项覆盖 1–9 项检查）。上一轮审稿意见：\n${JSON.stringify(
        lastRev
      )}`,
      { agentType: 'dalton-reviewer', label: `复审 ${r}`, phase: '审稿', schema: VERDICT, reviewDraft: reportPath }
    ),
  onReReviewBlock: (reRev, r) =>
    finish({
      revise_rounds: r,
      blocked: reRev.summary || '复审 block',
      resume_hint: blockResumeHint,
    }),
  onHandoff: (lastRev, r) => handoffToPm(lastRev, r),
  onLoopFailure: (r) => finish({ revise_rounds: r }),
  completeReviewFn: (r) => completeReview(r, reviewExpectedFiles(), hasArtifact),
  verdictOfFn: verdictOf,
  shaOfFn: shaOf,
  incomplete,
  reReviewFailSuffix: '，流程终止',
  incompleteReviewMsg: '审稿结果未覆盖 1–9 项检查或未完整声明检查文件，按审稿失败处理',
  incompleteReReviewMsg: (r) =>
    `第 ${r} 轮复审结果未覆盖 1–9 项检查或未完整声明检查文件，按复审失败处理，流程终止`,
})
if (loop.earlyReturn !== null) return loop.earlyReturn
const { review, lang2Done } = loop
let { rounds, finalReview, lang2Sha, reviewPassed } = loop
currentSha = loop.currentSha

// 笔记两轮：只对本次实际已生成的给人读 .md 笔记做两轮语言审查；model_dump/ 下机器报告免审。
const noteFiles = [
  `${R}/reconcile.md`,
  `${R}/thesis-calibration.md`,
  `${R}/management-delta.md`,
]
if (hasMapping) noteFiles.push(`${R}/mapping.md`)
if (hasModelDelta) noteFiles.push(`${R}/model-delta.md`)

const notesReview = !reportOk || !reviewPassed ? null : await runNotesLangReview(noteFiles, reportPath, '审稿', OUT)
if (reportOk && reviewPassed && notesReview === null) {
  incomplete.push('笔记语言审查失败（校准/对账笔记未完成两轮语言审查）')
}

// 第 2 轮语言审查：若首审直接通过（尚未润色），在此执行一次；
// 改了稿且未达 3 轮上限时补一次终稿审稿（若 revise 则进入正常修订分支）。
const preLang2Sha = currentSha
const lang2 = !reportOk || !reviewPassed || lang2Done ? null : await runLang2(currentSha)
if (!lang2Done) lang2Sha = lang2 === null ? null : shaOf(lang2)
if (reportOk && reviewPassed && lang2Sha === null) {
  incomplete.push('语言审查第 2 轮失败（结果或其 sha256 缺失/非法），未做终稿语言修改')
  reviewPassed = false
} else if (reportOk && reviewPassed && !lang2Done && lang2Sha !== preLang2Sha && !reviewTracker.capReached()) {
  currentSha = lang2Sha
  const finalRes = await loop.runFinalReviewCheck({
    runFinalReview: () =>
      agent(
        `终稿审稿（语言修改后）：审阅 ${reportPath}（被审草稿 sha256：${lang2Sha}）及 ${R}/ 下的对账与校准文件${modelPath ? `、最终模型 ${modelPath}` : ''}（只读不改任何文件）。${REVIEW_FOLLOWUP_RULE}重点：语言修改未动事实与数字，上一轮 must_fix 仍全部解决。按 dalton-reviewer 规范输出 JSON（\`files\` 必须声明实际检查的全部文件 \`${JSON.stringify(reviewExpectedFiles())}\`；verdict ∈ pass/revise/block；items 逐项覆盖 1–9 项检查）。`,
        { agentType: 'dalton-reviewer', label: '终稿审稿', phase: '审稿', schema: VERDICT, reviewDraft: reportPath }
      ),
    currentSha: lang2Sha,
    incompleteMsg: '终稿审稿结果未覆盖 1–9 项检查或未完整声明检查文件，按审稿失败处理',
  })
  if (finalRes.earlyReturn !== null) return finalRes.earlyReturn
  finalReview = finalRes.finalReview
  rounds = finalRes.rounds
  currentSha = finalRes.currentSha
  if ('lang2Sha' in finalRes) lang2Sha = finalRes.lang2Sha
  reviewPassed = finalRes.reviewPassed
}

const kp = await agent(
  `${base} 先核对 ${reportPath} 的 sha256 是否与修订后（${
    currentSha || '修订后记录值'
  }）一致。${modelPath ? `最终模型为 ${modelPath}（终态：${modelStatus}，账本：${modelVerificationPath}）。` : ''}然后汇总 ${R}/ 全部文件与审稿意见（${
    finalReview ? '见下' : '审稿缺席：只写 NO_CHANGE 以外结论为待审说明，不改核心支柱状态'
  }），按 .agents/skills/dalton-earnings-deep/references/calibration.md 第四节规范写知识层修订草案 ${R}/knowledge-revision.json（含顶层 \`verdict\`、\`agenda_ops\` 与 \`updates: {doc: {ops, reason, evidence_refs}}\`）：\`updates\` 覆盖 thesis 支柱信号与证据行、debate 变化、drivers 新读数、management 指引兑现行、lessons（前瞻错判的原因）；${modelsClause}；\`agenda_ops\` 读取工作区 data/agenda.json 中前瞻登记的 \`next_validations\` / \`open_questions\` 验证项 ID，仅对本季财报与电话会已给出明确证据的条目按 ID 结案，跨季或本季尚无法验证的条目保持未结案并按需改期，同时写入下季新增验证项；\`verdict\` 填事件五词终判。\n${
    finalReview ? JSON.stringify(finalReview) : ''
  }`,
  { agentType: 'general-purpose', label: '知识层修订草案', phase: '审稿', schema: OUT }
)

if (!reportOk) incomplete.push('八节点评失败（草稿或其 sha256 缺失/非法）')
if (lang1Failed) incomplete.push('语言审查第 1 轮失败（结果或其 sha256 缺失/非法），未按清单修改')
if (args.model_path && modelStatus === 'failed_unusable') incomplete.push('模型更新失败（无可读候选模型，须人工跟进）')
if (calibSha === null && reportOk) incomplete.push('校准与对账失败（结果或其 sha256 缺失/非法）')
if (review === null && calibSha !== null) incomplete.push('审稿失败')
if (!reviewPassed && !incomplete.length) incomplete.push('审稿未最终通过（无 pass 记录）')
if (kp === null) incomplete.push('知识层修订草案失败')

phase('产物核验')
const deliverables = [
  `${W}/drafts/${D}-deep-${Q}.md`,
  `${W}/drafts/${D}-deep-${Q}.md.language.json`,
  `${R}/reconcile.md`,
  `${R}/reconcile.md.language.json`,
  `${R}/reconcile.json`,
  `${R}/thesis-calibration.md`,
  `${R}/thesis-calibration.md.language.json`,
  `${R}/management-delta.md`,
  `${R}/management-delta.md.language.json`,
  `${R}/knowledge-revision.json`,
]
if (args.model_path) {
  if (modelVerificationPath) deliverables.push(modelVerificationPath)
  if (remainingIssuesPath) deliverables.push(remainingIssuesPath)
  if (hasMapping) deliverables.push(`${R}/mapping.md`, `${R}/mapping.md.language.json`)
  if (hasModelDelta) deliverables.push(`${R}/model-delta.md`, `${R}/model-delta.md.language.json`)
  if (modelPath) deliverables.push(modelPath)
}
await verifyDeliverables(deliverables, reportOk, incomplete, true, false)
return {
  ok: reportOk && reviewPassed && incomplete.length === 0,
  report: report && `${W}/drafts/${D}-deep-${Q}.md`,
  model_delta: hasModelDelta ? `${R}/model-delta.md` : null,
  model_file: modelPath,
  model_status: modelStatus,
  model_verification: modelVerificationPath,
  model_check: modelCheckPath,
  remaining_issues: remainingIssuesPath,
  reconcile: calib && `${R}/reconcile.md`,
  review_done: finalReview !== null,
  review_verdict: finalReview && verdictOf(finalReview),
  review_rounds: reviewTracker.count(),
  language_done: reportOk && lang1Sha !== null && lang2Sha !== null,
  revise_rounds: rounds,
  knowledge_revision: kp && `${R}/knowledge-revision.json`,
  incomplete,
}
