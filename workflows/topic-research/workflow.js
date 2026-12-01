export const meta = {
  name: 'topic-research',
  description: 'Dalton 专题研究：规划 → 一手 → 分簇取证/* DALTON_CAP:company_wiki|sales_notes|tmtb|funda_ai */∥内部记忆/* /DALTON_CAP *//* DALTON_CAP:guidepoint */∥专家/* /DALTON_CAP */ → 交叉验证与盲区 → 写作 → 数字核验 → 独立审稿 → 修订',
}

/* DALTON_INCLUDE:_shared/review_loop.js */

const { topic, slug, horizon, workspace_dir: W, as_of: D } = args
const related = args.related_tickers || []
const dateTag = D || 'latest'
const topicSlug = slug || 'topic'
// 行业分支（sector layer P1）：行业工作区由 Home 以 subject_kind=sector 启动；
// 不传或传 company 时与既有公司工作区路径完全一致。
const isSector = args.subject_kind === 'sector'
const R = `${W}/research/${dateTag}-topic-${topicSlug}`
const S = '.agents/skills/dalton-topic-research'
const base = `先读 .agents/skills/dalton-conventions/SKILL.md 与 ${S}/SKILL.md、${S}/references/principles.md；专题：「${topic}」，时间范围：${
  horizon || '优先近 30 天（6 个月以上标日期，12 个月以上仅作背景）'
}，相关公司：${related.join(', ') || '见规划'}。/* DALTON_CAP:company_wiki */公司 Wiki 只读，仅用于检索参考。/* /DALTON_CAP */${
  isSector
    ? '本工作区是行业工作区（绑定 sector 覆盖单元）：行业认知从 data/sector.json 与 data/thesis.json、data/drivers.json、data/agenda.json 读（没有 management/company 文档，也不得创建）；成员清单以 data/sector.json 的 members 为准，不给行业编 ticker。'
    : ''
}`

// Keep schema nesting depth <= 4 (well within schema_max_depth=5)
const PLAN_SCHEMA = {
  type: 'object',
  properties: {
    file: { type: 'string' },
    clusters: { type: 'array', items: { type: 'object' } },
    questions: { type: 'array', items: { type: 'string' } },
    summary: { type: 'string', minLength: 1 },
  },
  required: ['file', 'clusters', 'questions'],
}

const OUT = {
  type: 'object',
  properties: {
    files: { type: 'array', items: { type: 'string', minLength: 1 } },
    summary: { type: 'string', minLength: 1 },
    sha256: { type: 'string', minLength: 64 },
    gaps: { type: 'array', items: { type: 'string' } },
  },
  required: ['files', 'summary'],
}

const VERDICT = {
  type: 'object',
  properties: {
    verdict: { type: 'string', enum: ['pass', 'revise', 'block'] },
    summary: { type: 'string', minLength: 1 },
    must_fix: { type: 'array', items: { type: 'string', minLength: 1 } },
    // items 元素的键（check/result/reason/lines）由 dalton-reviewer 的提示词契约约束，
    // 结构深度保持在平台 schema_max_depth 限制内（元素键不展开为 schema 节点）。
    items: { type: 'array', items: { type: 'object' } },
  },
  required: ['verdict', 'summary', 'items'],
}

const HASH = {
  type: 'object',
  properties: {
    files: { type: 'array', items: { type: 'string', minLength: 1 } },
  },
  required: ['files'],
}
const verdictOf = (r) => {
  // pass 但 must_fix 非空按 revise 处理，与服务端 publish/review.py 的规则一致
  //（提示词第 1 批第 2 轮 #2）。
  if (r && typeof r === 'object' && r.verdict === 'pass' && Array.isArray(r.must_fix) && r.must_fix.length) {
    return 'revise'
  }
  return r && typeof r === 'object' ? r.verdict : null
}
// 审稿结果与 dalton-reviewer 提示词、服务端发布审稿（publish/review.py）同一契约：
// items 必须逐项覆盖 1–9 项检查；缺项的结果不可作为 verdict 使用（fail-closed）。
const REVIEW_CHECKS = [1, 2, 3, 4, 5, 6, 7, 8, 9]
const completeReview = (r) => {
  if (!r || typeof r !== 'object') return false
  const items = Array.isArray(r.items) ? r.items : []
  const done = new Set()
  for (const it of items) {
    if (
      it &&
      typeof it === 'object' &&
      Number.isInteger(it.check) &&
      it.check >= 1 &&
      it.check <= 9 &&
      (it.result === 'pass' || it.result === 'revise')
    ) {
      done.add(it.check)
    }
  }
  return REVIEW_CHECKS.every((c) => done.has(c))
}
const DRAFT_OUT = { ...OUT, required: ['files', 'summary', 'sha256'] }
const shaOf = (r) =>
  r && typeof r === 'object' && typeof r.sha256 === 'string' && /^[0-9a-f]{64}$/.test(r.sha256)
    ? r.sha256
    : null

// B1：支线产物缺失判定（各 workflow 同一实现；workflow 之间没有共用 js 模块的
// 机制，改动需同步全部 workflow.js）。子任务返回 null、files/file 为空、或（经
// 只读核验子任务确认）声明的产物文件不存在/为空（0 字节或只有空白），都算缺失；
// workflow 自己碰不到文件系统，最后一项由支线核验子任务在盘上确认。
const branchArtifacts = (v) => {
  if (v === null || typeof v !== 'object') return []
  const out = []
  if (typeof v.file === 'string' && v.file.trim()) out.push(v.file.split('|', 1)[0].trim())
  for (const f of Array.isArray(v.files) ? v.files : []) {
    if (typeof f === 'string' && f.trim()) out.push(f.split('|', 1)[0].trim())
  }
  return out.filter(Boolean)
}
const PROBE_OUT = {
  type: 'object',
  properties: {
    files: { type: 'array', items: { type: 'string', minLength: 1 } },
  },
  required: ['files'],
}
// 返回每个路径的 "<路径>|ok" / "<路径>|missing"；结果不完整（漏路径、格式不对）
// 一律算核验失败（fail-closed），返回 null。paths 的每一项可以是路径或
// [路径, 最小字节数]（契约 min_bytes；缺省 1，即非空白即可）。
const probeBranchFiles = async (paths) => {
  const entries = paths.map((p) => (Array.isArray(p) ? p : [p, 1]))
  const r = await agent(
    `只读核验以下支线产物文件是否存在、非空白且达到字节数下限（不写任何文件）。逐个执行 bash：f='<路径>'；n=<字节数下限>；test -e "$f" && [ "$(wc -c < "$f")" -ge "$n" ] && [ -n "$(tr -d '[:space:]' < "$f")" ] && echo "$f|ok" || echo "$f|missing"。返回 files 数组：每项为上述一行的原样输出（<路径>|ok 或 <路径>|missing）：\n${entries
      .map(([p, min]) => `- ${p}（至少 ${min} 字节）`)
      .join('\n')}`,
    { agentType: 'dalton-evidence', label: '支线核验', phase: '分簇取证', schema: PROBE_OUT, checkFiles: false }
  )
  if (r === null || typeof r !== 'object' || !Array.isArray(r.files)) return null
  const answered = new Set()
  for (const entry of r.files) {
    if (typeof entry !== 'string') return null
    const bar = entry.lastIndexOf('|')
    const path = bar > 0 ? entry.slice(0, bar) : ''
    const verdict = bar > 0 ? entry.slice(bar + 1) : ''
    if (!path || (verdict !== 'ok' && verdict !== 'missing')) return null
    answered.add(path)
  }
  if (entries.some(([p]) => !answered.has(p))) return null
  return r.files
}
// B1 共用出口：缺口凑不满契约底线（含全部缺失）与核验失败都停在交叉验证之前，
// 文案与审稿 block 一致，主线程补数后用原参数 resume 重跑（已完派发按 journal
// 复用）。
const RESUME_HINT = '用启动时的同一组参数 + resume=<.progress.json 里的 run_id> 重跑：label、prompt 哈希与产物哈希一致的已完派发会直接复用，缺失支线重新派发（其提示词已写明“若目标文件已存在，先读并核对，缺什么补什么”）'

phase('规划')
const plan = await agent(
  `${base} 阶段 0 规划：参考 ${S}/references/clusters-investment.md 设计 3–6 个检索簇（每簇含 id, name, queries（5–8 条中英文检索词）、预期信息类型、关键来源、盲区），锁定报告框架与 5–8 个核心问题（${
    (args.core_questions || []).join('；') || '按主题拆解'
  }）、预期矛盾与数字核验清单，写 ${R}/plan.md。返回 file、clusters（最多 6 个对象，每项含 id, name, queries）、questions、summary。`,
  { agentType: 'general-purpose', label: '规划', phase: '规划', schema: PLAN_SCHEMA }
)
if (plan === null) {
  return { ok: false, reason: '专题规划阶段失败', incomplete: ['专题规划阶段失败'] }
}

phase('一手材料')
const primary = await agent(
  `${base} 阶段 0.5 一手材料：规划见 ${R}/plan.md。涉及上市公司（${
    related.join(', ') || '按规划'
  }）时读最近定期报告与 8-K 附件、1–2 次电话会、近 6 个月卖方报告/* DALTON_CAP:alphaengine */；行业/宏观题读 /* DALTON_CAP:batch4_connectors */dalton_alphaengine（AlphaEngine 行业检索）/* DALTON_CAP_ELSE */AlphaEngine 行业检索/* /DALTON_CAP *//* DALTON_CAP:company_wiki|sales_notes|tmtb|funda_ai */与研究库/* /DALTON_CAP *//* DALTON_CAP_ELSE *//* DALTON_CAP:company_wiki|sales_notes|tmtb|funda_ai */；行业/宏观题结合研究库、公开行业报告与宏观数据检索/* DALTON_CAP_ELSE */；行业/宏观题结合公开行业报告与宏观数据检索/* /DALTON_CAP *//* /DALTON_CAP */，写 ${R}/primary.md。若目标文件已存在，先读并核对，缺什么补什么，不必推倒重写。`,
  { agentType: 'dalton-evidence', label: '一手材料', phase: '一手材料', schema: OUT }
)

phase('分簇取证')
const clusters = (plan.clusters || []).slice(0, 6)
/* DALTON_CAP:company_wiki|sales_notes|tmtb|funda_ai|guidepoint */const _discoveredServers =
  args.discovered_mcp_servers && typeof args.discovered_mcp_servers === 'object' && !Array.isArray(args.discovered_mcp_servers)
    ? args.discovered_mcp_servers
    : null
/* /DALTON_CAP *//* DALTON_CAP:company_wiki|sales_notes|tmtb|funda_ai */const _INTERNAL_DIRECT_SERVERS = [/* DALTON_CAP:company_wiki */'dalton_company_wiki',/* /DALTON_CAP *//* DALTON_CAP:sales_notes */'dalton_sales_notes',/* /DALTON_CAP *//* DALTON_CAP:tmtb */'dalton_tmtb',/* /DALTON_CAP *//* DALTON_CAP:funda_ai */'dalton_funda_ai',/* /DALTON_CAP */]
const _INTERNAL_FED_SERVERS = ['dalton_research_all']
const _isUsableInternalServer = (cfg, name) => {
  if (!cfg || typeof cfg !== 'object' || Array.isArray(cfg)) return false
  const entry = cfg[name]
  if (!entry || typeof entry !== 'object') return false
  if (entry.enabled === false) return false
  if (!Array.isArray(entry.tools) || entry.tools.length === 0) return false
  return entry.tools.some((t) => {
    const tn = typeof t === 'string' ? t : t && t.name
    return tn === 'search' || tn === 'list' || tn === 'read'/* DALTON_CAP:sales_notes */ || tn === 'sales_mail'/* /DALTON_CAP */
  })
}
const _usableDirectInternalServers = _INTERNAL_DIRECT_SERVERS.filter((n) => _isUsableInternalServer(_discoveredServers, n))
const _serverInternalDecision =
  args.internal_memory_decision && typeof args.internal_memory_decision === 'object'
    ? args.internal_memory_decision
    : null
const _directInternalOk = _usableDirectInternalServers.length > 0
const _fedInternalUsable = _INTERNAL_FED_SERVERS.some((n) => _isUsableInternalServer(_discoveredServers, n))
const _fedInternalFallback =
  _serverInternalDecision && typeof _serverInternalDecision.run === 'boolean'
    ? _serverInternalDecision.run && _serverInternalDecision.mode === 'federated'
    : !_directInternalOk && _fedInternalUsable
const _runInternalBranch =
  _serverInternalDecision && typeof _serverInternalDecision.run === 'boolean'
    ? _serverInternalDecision.run
    : _directInternalOk || _fedInternalFallback
const _internalServersPrompt = _usableDirectInternalServers.length
  ? _usableDirectInternalServers.map((n) => (n === 'dalton_company_wiki' ? `${n}（只读）` : n)).join('、')
  : _INTERNAL_DIRECT_SERVERS.map((n) => (n === 'dalton_company_wiki' ? `${n}（只读）` : n)).join('、')
/* /DALTON_CAP *//* DALTON_CAP:guidepoint */const _isUsableGuidepointServer = (cfg) => {
  if (!cfg || typeof cfg !== 'object' || Array.isArray(cfg)) return false
  const entry = cfg.dalton_guidepoint
  if (!entry || typeof entry !== 'object') return false
  if (entry.enabled === false) return false
  if (!Array.isArray(entry.tools) || entry.tools.length === 0) return false
  return entry.tools.some((t) => {
    const tn = typeof t === 'string' ? t : t && t.name
    return tn === 'search_library'
  })
}
const _serverGuidepointDecision =
  args.guidepoint_decision && typeof args.guidepoint_decision === 'object'
    ? args.guidepoint_decision
    : null
const _runGuidepointBranch =
  _serverGuidepointDecision && typeof _serverGuidepointDecision.run === 'boolean'
    ? _serverGuidepointDecision.run
    : _isUsableGuidepointServer(_discoveredServers)
/* /DALTON_CAP */const evTasks = [
  ...clusters.map((c, idx) => () => {
    const cid = c.id || `c${idx + 1}`
    const cname = c.name || `簇 ${idx + 1}`
    const qs = Array.isArray(c.queries) ? c.queries.join(' / ') : ''
    return agent(
      `${base} 阶段 2 分簇取证（${cid}：${cname}）：检索词 [${qs}]。跑完全部检索词，精读 3–5 篇全文；输出 Facts / Direct Quotes / Timeline / Contradictions / 全文摘录 / Sources 到 ${R}/cluster-${cid}.md。`,
      { agentType: 'dalton-evidence', label: `取证 ${cname}`, phase: '分簇取证', schema: OUT }
    )
  }),
/* DALTON_CAP:company_wiki|sales_notes|tmtb|funda_ai */  ...(_runInternalBranch
    ? [
        () =>
          agent(
            _fedInternalFallback
              ? `${base} 阶段 2 内部记忆检索：通过跨库研究连接器 dalton_research_all 检索内部研究库（只读），中英文结合，写 ${R}/internal-memory.md。`
              : `${base} 阶段 2 内部记忆检索：检索已启用的研究连接器（${_internalServersPrompt}${_fedInternalUsable ? '，或 dalton_research_all 跨库检索' : ''}），中英文结合，写 ${R}/internal-memory.md。`,
            { agentType: 'dalton-evidence', label: '内部记忆', phase: '分簇取证', schema: OUT }
          ),
      ]
    : []),
/* /DALTON_CAP *//* DALTON_CAP:guidepoint */  ...(_runGuidepointBranch
    ? [
        () =>
          agent(
            `${base} 阶段 2 专家纪要检索：调用 dalton_guidepoint.search_library 用英文检索 Guidepoint 1–2 轮，标明专家身份并隐去姓名，原话引用 ≤20 个英文词并带出处，写 ${R}/guidepoint.md。`,
            { agentType: 'dalton-evidence', label: '专家纪要', phase: '分簇取证', schema: OUT }
          ),
      ]
    : []),
/* /DALTON_CAP */]
const evResults = await parallel(evTasks)

// B1：contract 要求 primary.md（≥100 字节）、cluster-* ≥3 个（各 ≥100 字节）/* DALTON_CAP:company_wiki,guidepoint|sales_notes,guidepoint|tmtb,guidepoint|funda_ai,guidepoint */、
// internal-memory.md 与 guidepoint.md（各 ≥50 字节）/* /DALTON_CAP */必交。取证子任务返回
// null/files 为空、或核验发现在盘缺失/过小，都算缺失；凑不满底线（含全部缺失）
// 停在交叉验证之前，出口与审稿 block 同一段文案。个别簇缺失但底线仍够时不
// block：缺失簇写进 incomplete、传给写作提示词并在返回值里列出。
const clusterFiles = clusters.map((c, idx) => `${R}/cluster-${c.id || `c${idx + 1}`}.md`)
const clusterNames = clusters.map((c, idx) => c.name || `簇 ${idx + 1}`)
/* DALTON_CAP:company_wiki|sales_notes|tmtb|funda_ai */const internalFile = `${R}/internal-memory.md`
/* /DALTON_CAP *//* DALTON_CAP:guidepoint */const guidepointFile = `${R}/guidepoint.md`
/* /DALTON_CAP */const primaryFile = `${R}/primary.md`
const clusterOnDisk = clusters.map((_, i) => branchArtifacts(evResults[i]).length > 0)
/* DALTON_CAP:company_wiki|sales_notes|tmtb|funda_ai */let internalOnDisk = _runInternalBranch ? branchArtifacts(evResults[clusters.length]).length > 0 : false
/* /DALTON_CAP *//* DALTON_CAP:guidepoint,company_wiki|guidepoint,sales_notes|guidepoint,tmtb|guidepoint,funda_ai */let guidepointOnDisk = _runGuidepointBranch ? branchArtifacts(evResults[clusters.length + (_runInternalBranch ? 1 : 0)]).length > 0 : false
/* /DALTON_CAP *//* DALTON_CAP:!company_wiki,!sales_notes,!tmtb,!funda_ai,guidepoint */let guidepointOnDisk = _runGuidepointBranch ? branchArtifacts(evResults[clusters.length]).length > 0 : false
/* /DALTON_CAP */let primaryOnDisk = branchArtifacts(primary).length > 0
// 缺失簇在核验前先按子任务回报算一遍（核验失败的出口要用），核验后再按在盘
// 结果重算；此后所有出口（取证缺失 block、审稿 block、最终返回）都带上。
let missingClusters = clusters
  .map((_, i) => (clusterOnDisk[i] ? null : clusterNames[i]))
  .filter(Boolean)
let missingClusterIds = clusters
  .map((c, i) => (clusterOnDisk[i] ? null : c.id || `c${i + 1}`))
  .filter(Boolean)
const toProbe = [
  ...(primaryOnDisk ? [[primaryFile, 100]] : []),
  ...clusterFiles.filter((_, i) => clusterOnDisk[i]).map((p) => [p, 100]),
/* DALTON_CAP:company_wiki|sales_notes|tmtb|funda_ai */  ...(internalOnDisk ? [[internalFile, 50]] : []),
/* /DALTON_CAP *//* DALTON_CAP:guidepoint */  ...(guidepointOnDisk ? [[guidepointFile, 50]] : []),
/* /DALTON_CAP */]
if (toProbe.length) {
  const probe = await probeBranchFiles(toProbe)
  if (probe === null) {
    return {
      ok: false,
      blocked: '支线核验子任务失败，无法确认取证产物在盘',
      incomplete: [
        `支线核验子任务失败（无法确认产物文件存在且非空；按子任务回报缺失的簇：${
          missingClusters.join('、') || '无'
        }），已停在交叉验证之前；请重试或补数后用启动时的同一组参数 + resume=<.progress.json 里的 run_id> 重跑`,
      ],
      missing_clusters: missingClusterIds,
      resume_hint: '用启动时的同一组参数 + resume=<.progress.json 里的 run_id> 重跑：label、prompt 哈希与产物哈希一致的已完派发会直接复用，失败支线重新派发',
    }
  }
  for (const entry of probe) {
    if (!entry.endsWith('|missing')) continue
    const path = entry.slice(0, -'|missing'.length)
    const idx = clusterFiles.indexOf(path)
    if (idx >= 0) clusterOnDisk[idx] = false
/* DALTON_CAP:company_wiki|sales_notes|tmtb|funda_ai */    else if (path === internalFile) internalOnDisk = false
/* /DALTON_CAP *//* DALTON_CAP:guidepoint */    else if (path === guidepointFile) guidepointOnDisk = false
/* /DALTON_CAP */    else if (path === primaryFile) primaryOnDisk = false
  }
  missingClusters = clusters
    .map((_, i) => (clusterOnDisk[i] ? null : clusterNames[i]))
    .filter(Boolean)
  missingClusterIds = clusters
    .map((c, i) => (clusterOnDisk[i] ? null : c.id || `c${i + 1}`))
    .filter(Boolean)
}
// 底线之外的个别簇缺失：不 block，随报告与返回值交代。
const presentClusters = clusterOnDisk.filter(Boolean).length
const topicMissing = []
if (!primaryOnDisk) topicMissing.push('一手材料')
if (presentClusters < 3)
  topicMissing.push(`cluster-*.md 完整产物不足 3 个（现 ${presentClusters} 个）`)
/* DALTON_CAP:company_wiki|sales_notes|tmtb|funda_ai */if (_runInternalBranch && !internalOnDisk) topicMissing.push('内部记忆检索')
/* /DALTON_CAP *//* DALTON_CAP:guidepoint */if (_runGuidepointBranch && !guidepointOnDisk) topicMissing.push('专家纪要检索')
/* /DALTON_CAP */if (topicMissing.length) {
  return {
    ok: false,
    blocked: `取证支线缺失：${topicMissing.join('、')}`,
    incomplete: [
      `取证支线缺失：${topicMissing.join('、')}，已停在交叉验证之前；补齐缺失产物后用启动时的同一组参数 + resume=<.progress.json 里的 run_id> 重跑，label、prompt 哈希与产物哈希一致的已完派发会直接复用`,
    ],
    missing_clusters: missingClusterIds,
    resume_hint: RESUME_HINT,
  }
}

phase('交叉验证与盲区')
const cross = await agent(
  `${base} 阶段 3 交叉验证 + 阶段 3.5 盲区检查：读 ${R}/ 下全部取证文件（primary.md、cluster-*.md/* DALTON_CAP:company_wiki|sales_notes|tmtb|funda_ai */${_runInternalBranch ? '、internal-memory.md' : ''}/* /DALTON_CAP *//* DALTON_CAP:guidepoint */${_runGuidepointBranch ? '、guidepoint.md' : ''}/* /DALTON_CAP */），跨簇互证升级置信度（【高】≥3 独立源、【中】2 源、【低】单源）；矛盾保留各方原话（【冲突】），不折中合并；检查盲区并写 ${R}/cross-check.md，结尾写“盲区检查完成”。若仍有必须补查的盲区，放入返回 JSON 的 gaps 数组（最多 2 项）。`,
  { agentType: 'general-purpose', label: '交叉验证与盲区', phase: '交叉验证与盲区', schema: OUT }
)

if (cross && Array.isArray(cross.gaps) && cross.gaps.length > 0) {
  const suppGaps = cross.gaps.slice(0, 2)
  await parallel(
    suppGaps.map((g, idx) => () =>
      agent(
        `${base} 阶段 3.5 盲区补查 #${idx + 1}：针对盲区「${g}」补充检索一手材料/* DALTON_CAP:alphaengine */、内部库或 AlphaEngine/* /DALTON_CAP *//* DALTON_CAP:!alphaengine,company_wiki|!alphaengine,sales_notes|!alphaengine,tmtb|!alphaengine,funda_ai */、内部研究库/* /DALTON_CAP *//* DALTON_CAP:!alphaengine,!company_wiki,!sales_notes,!tmtb,!funda_ai */与公开资料/* /DALTON_CAP */，写 ${R}/supplement-${
          idx + 1
        }.md。`,
        { agentType: 'dalton-evidence', label: `盲区补查 ${idx + 1}`, phase: '交叉验证与盲区', schema: OUT }
      )
    )
  )
}

phase('写作与数字核验')
const draftPath = `${W}/drafts/${dateTag}-topic-${topicSlug}.md`
const draft = await agent(
  `${base} 阶段 4 写作：按 ${S}/templates/topic.md 综合 ${R}/ 下全部材料写专题报告到 ${draftPath}（含逐条置信度标签、“对覆盖公司的含义”表、情景推演、信息缺口与局限、数字核验表占位、Sources）${
    missingClusters.length ? `。缺失簇：${missingClusters.join('、')}，对应内容在“信息缺口与局限”写明缺什么与已尝试路径` : ''
  }。跑 python ${S}/scripts/validate_topic.py --input ${draftPath} --json 到通过，返回成稿路径与 sha256。`,
  { agentType: 'general-purpose', label: '专题写作', phase: '写作与数字核验', schema: DRAFT_OUT }
)

// 第 1 轮语言审查：专题报告写完之后、数字核验与第一次独立审稿之前（改稿会换哈希，必须先改再送审）。
const draftSha0 = draft === null ? null : shaOf(draft)
phase('语言审查')
const lang1 =
  draftSha0 === null
    ? null
    : await agent(
        `对 ${draftPath} 做第 1 轮语言审查：调用工具 check_language(draft_path="${draftPath}", round=1)（只标问题），读 ${draftPath}.language.md 清单，按清单逐条修改 ${draftPath}（只改语言表达，不动事实、数字、术语、引用编号与判断强度；工具报错就不改稿并在 summary 里原样汇报错误）。改完跑 python ${S}/scripts/validate_topic.py --input ${draftPath} --json 确认仍通过，返回 ${draftPath} 的 sha256。`,
        { agentType: 'general-purpose', label: '语言审查 1', phase: '语言审查', schema: DRAFT_OUT }
      )
const lang1Sha = lang1 === null ? null : shaOf(lang1)
const lang1Failed = draftSha0 !== null && lang1Sha === null

const audit =
  draft === null
    ? null
    : await agent(
        `${base} 阶段 5 数字核验：对 ${draftPath} 里每个关键数字核对 SEC filing（dalton_sec）与行情/一致预期接口（价格、市值、PE、净现金、营收、净利、分红回购、capex），输出 PASS/FAIL 核验表到 ${R}/number-audit.md。`,
        { agentType: 'dalton-evidence', label: '数字核验', phase: '写作与数字核验', schema: OUT }
      )

phase('独立审稿与修订')
const incomplete = []
// 缺失簇信息在取证门就初始化（见 missingClusters/missingClusterIds），所有出口都带上。
if (missingClusters.length)
  incomplete.push(`分簇取证失败（${missingClusters.join('、')}），缺口已传给写作并在报告中交代`)
const reviewTracker = createReviewTracker(args.__prior_review_rounds)
const openItemsPath = `${R}/review-open-items.md`
const runLang2 = async () =>
  await agent(
    `对 ${draftPath} 做第 2 轮语言审查：调用工具 check_language(draft_path="${draftPath}", round=2)，读 ${draftPath}.language.md 清单，按清单逐条完成终稿语言修改（只改语言表达，不动事实、数字、术语、引用编号与判断强度；工具报错就不改稿并在 summary 里原样汇报错误）。若草稿有改动，再调用一次 check_language(draft_path="${draftPath}", round=2) 对终稿复核（记录追加在同一 json），并跑 python ${S}/scripts/validate_topic.py --input ${draftPath} --json 确认仍通过。返回 ${draftPath} 最终 sha256。`,
    { agentType: 'general-purpose', label: '语言审查 2', phase: '独立审稿与修订', schema: DRAFT_OUT }
  )
const draftSha = lang1Sha || draftSha0
const draftOk = draft !== null && draftSha !== null
const reviewEntry = await enterReviewLoop({
  argsObj: args,
  draftPath,
  draftOk,
  initialSha: draftSha,
  reviewTracker,
  runLang2,
  runInitialReview: (sha) =>
    agent(
      `审阅 ${draftPath}（被审草稿 sha256：${
        sha || '未知'
      }）及 ${R}/number-audit.md、${R}/cross-check.md（只读不改文件）。检查：无据断言、逻辑漏洞、盲点、来源偏差、矛盾是否保留原话、低置信度占比是否异常（<15% 提示注水）、对覆盖公司的驱动变量传导是否具体。${REVIEW_ROUND1_RULE}按 dalton-reviewer 规范输出 JSON（verdict ∈ pass/revise/block，pass=可发布、block=不得发布；items 逐项覆盖 1–9 项检查）。`,
      { agentType: 'dalton-reviewer', label: '独立审稿', phase: '独立审稿与修订', schema: VERDICT, reviewDraft: draftPath }
    ),
  completeReviewFn: completeReview,
  verdictOfFn: verdictOf,
  shaOfFn: shaOf,
  incomplete,
})
let review = reviewEntry.review
let lang2Sha = reviewEntry.lang2Sha
let lang2Done = reviewEntry.lang2Done

const handoffToPm = async (lastReview, currentRounds) => {
  const { items, savedPath } = await writeReviewOpenItems({
    openItemsPath,
    workflowName: 'topic-research',
    draftPath,
    reviewRounds: reviewTracker.count(),
    review: lastReview,
    phaseName: '独立审稿与修订',
  })
  const instruction = pmHandoffInstruction(savedPath, reviewTracker.count())
  if (savedPath === null) {
    incomplete.push(`写入剩余问题清单 ${openItemsPath} 失败`)
  }
  incomplete.push(instruction)
  log(instruction)
  return {
    ok: false,
    handoff_to_pm: true,
    do_not_resume: true,
    draft: draftPath,
    number_audit: audit && `${R}/number-audit.md`,
    review_done: lastReview !== null,
    review_verdict: lastReview && verdictOf(lastReview),
    review_rounds: reviewTracker.count(),
    revise_rounds: currentRounds,
    review_open_items: savedPath,
    open_items: items,
    next_action: '不要再续跑，向用户报告剩余问题',
    pm_instruction: instruction,
    missing_clusters: missingClusterIds,
    incomplete,
  }
}

if (review && verdictOf(review) === 'block') {
  if (reviewTracker.capReached()) {
    return await handoffToPm(review, 0)
  }
  incomplete.push(`审稿 block：${review.summary || '存在不可修订级问题'}`)
  return {
    ok: false,
    blocked: review.summary || '审稿 block',
    draft: draftPath,
    number_audit: audit && `${R}/number-audit.md`,
    review_rounds: reviewTracker.count(),
    missing_clusters: missingClusterIds,
    incomplete,
    resume_hint:
      '修订报告后用启动时的同一组参数 + resume=<.progress.json 里的 run_id> 重跑：label、prompt 哈希与产物哈希一致的已完派发（取证支线等）会直接复用，成稿及之后的阶段重新派发',
  }
}

// revise → 修订 → 复审；单次运行最多 2 轮，跨续跑终审总轮数封顶 3 轮。
// 知识层草案与是否修订无关：pass 路径也要生成。
let fix = null
let finalReview = review
let rounds = reviewEntry.rounds
let currentDraftSha = reviewEntry.currentSha
let reviewPassed = review !== null && verdictOf(review) === 'pass'
while (
  finalReview &&
  verdictOf(finalReview) === 'revise' &&
  rounds < MAX_IN_RUN_REVISE_ROUNDS &&
  !reviewTracker.capReached()
) {
  rounds += 1
  fix = await agent(
    `${base} 阶段 7 修订（第 ${rounds} 轮）：先核对 ${draftPath} 的 sha256 是否与审稿前（${
      currentDraftSha || '当前记录值'
    }）一致；把 ${R}/number-audit.md 的核验表并入报告（FAIL 项修成正值并标【更正】），按审稿意见修复全部 P0，跑 python ${S}/scripts/validate_topic.py --input ${draftPath} --json 到通过。审稿意见：\n${JSON.stringify(
      finalReview
    )}`,
    { agentType: 'general-purpose', label: `修订 ${rounds}`, phase: '独立审稿与修订', schema: DRAFT_OUT }
  )
  const fixedSha = fix === null ? null : shaOf(fix)
  if (fixedSha === null) {
    incomplete.push(`第 ${rounds} 轮修订失败（修订结果或其 sha256 缺失/非法），未复审`)
    break
  }
  currentDraftSha = fixedSha
  if (!lang2Done && reviewTracker.needLang2BeforeFreshReview()) {
    lang2Sha = await runPreReviewLang2(runLang2, shaOf, incomplete)
    if (lang2Sha === null) break
    lang2Done = true
    currentDraftSha = lang2Sha
  }
  const reReviewRaw = await agent(
    `复审（第 ${rounds} 轮修订后）：审阅 ${draftPath}（被审草稿 sha256：${
      currentDraftSha
    }）及 ${R}/number-audit.md、${R}/cross-check.md（只读不改文件）。${REVIEW_FOLLOWUP_RULE}重点核对上一轮 must_fix 是否全部解决、validate_topic 是否仍通过。按 dalton-reviewer 规范输出 JSON（verdict ∈ pass/revise/block；items 逐项覆盖 1–9 项检查）。上一轮审稿意见：\n${JSON.stringify(
      finalReview
    )}`,
    { agentType: 'dalton-reviewer', label: `复审 ${rounds}`, phase: '独立审稿与修订', schema: VERDICT, reviewDraft: draftPath }
  )
  if (reReviewRaw === null) {
    incomplete.push(`第 ${rounds} 轮复审失败`)
    break
  }
  if (!completeReview(reReviewRaw)) {
    incomplete.push(`第 ${rounds} 轮复审结果未覆盖 1–9 项检查，按复审失败处理`)
    break
  }
  const reReview = reviewTracker.consume(reReviewRaw)
  currentDraftSha = reviewTracker.lastDraftSha() || currentDraftSha
  if (verdictOf(reReview) === 'block') {
    if (reviewTracker.capReached()) {
      return await handoffToPm(reReview, rounds)
    }
    incomplete.push(`复审 block：${reReview.summary || '存在不可修订级问题'}`)
    return {
      ok: false,
      blocked: reReview.summary || '复审 block',
      draft: draftPath,
      number_audit: audit && `${R}/number-audit.md`,
      review_rounds: reviewTracker.count(),
      revise_rounds: rounds,
      missing_clusters: missingClusterIds,
      incomplete,
      resume_hint:
        '修订报告后用启动时的同一组参数 + resume=<.progress.json 里的 run_id> 重跑：label、prompt 哈希与产物哈希一致的已完派发（取证支线等）会直接复用，成稿及之后的阶段重新派发',
    }
  }
  finalReview = reReview
}
reviewPassed = finalReview !== null && verdictOf(finalReview) === 'pass'
if (!reviewPassed && finalReview !== null && verdictOf(finalReview) === 'revise' && reviewTracker.capReached()) {
  return await handoffToPm(finalReview, rounds)
}

// 笔记两轮：一次写完、不再改的取证/核验笔记同样审两轮——第 1 轮审完按清单改，
// 第 2 轮复核（改动过的文件再补一次 round=2 确认，绑定终态哈希）。
const notesReview =
  !draftOk || !reviewPassed
    ? null
    : await agent(
        `对本次运行产出、给人读的 .md 笔记逐一做两轮语言审查（规则见 .agents/skills/dalton-language/SKILL.md，只标问题）。每个文件依次：1) 调用工具 check_language(draft_path="<文件>", round=1)，读 <文件>.language.md 清单并按清单修改（只改语言表达，不动事实、数字、术语、引用编号与判断强度；工具报错就不改稿并在 summary 里原样汇报错误）；2) 调用 check_language(draft_path="<文件>", round=2) 复核；若第 1 轮后改过稿，改完再调用一次 round=2 确认（记录追加在同一 json）。\n文件清单：\n- ${R}/plan.md\n- ${R}/primary.md\n/* DALTON_CAP:company_wiki|sales_notes|tmtb|funda_ai */${_runInternalBranch ? `- ${R}/internal-memory.md\n` : ''}/* /DALTON_CAP *//* DALTON_CAP:guidepoint */${_runGuidepointBranch ? `- ${R}/guidepoint.md\n` : ''}/* /DALTON_CAP */- ${R}/cross-check.md\n- ${R}/number-audit.md\n清单之外本次运行写的其他给人读的 .md 一并同法处理；json/xlsx 等机器文件、bg_data/、data/、lenses_work/、model_dump/ 下的文件、知识层渲染文件与 .audit/.annotated/.language 侧车不审。返回处理过的文件列表与摘要。`,
        { agentType: 'general-purpose', label: '笔记语言审查', phase: '独立审稿与修订', schema: OUT }
      )
if (draftOk && reviewPassed && notesReview === null) {
  incomplete.push('笔记语言审查失败（取证/核验笔记未完成两轮语言审查）')
}

// 第 2 轮语言审查：若前面未在最后一个可用审稿轮次前执行，则在通过后执行一次；
// 改了稿且仍有审稿额度时补一次终稿审稿绑定终稿哈希，确保终审不超过 3 轮。
const preLang2Sha = currentDraftSha
const lang2 = !draftOk || !reviewPassed || lang2Done ? null : await runLang2()
if (!lang2Done) lang2Sha = lang2 === null ? null : shaOf(lang2)
if (draftOk && reviewPassed && lang2Sha === null) {
  incomplete.push('语言审查第 2 轮失败（结果或其 sha256 缺失/非法），未做终稿语言修改')
  reviewPassed = false
} else if (draftOk && reviewPassed && !lang2Done && lang2Sha !== preLang2Sha && !reviewTracker.capReached()) {
  currentDraftSha = lang2Sha
  const finalCheckRaw = await agent(
    `终稿审稿（语言修改后）：审阅 ${draftPath}（被审草稿 sha256：${lang2Sha}）及 ${R}/number-audit.md、${R}/cross-check.md（只读不改文件）。${REVIEW_FOLLOWUP_RULE}重点：语言修改未动事实与数字，上一轮 must_fix 仍全部解决。按 dalton-reviewer 规范输出 JSON（verdict ∈ pass/revise/block；items 逐项覆盖 1–9 项检查）。`,
    { agentType: 'dalton-reviewer', label: '终稿审稿', phase: '独立审稿与修订', schema: VERDICT, reviewDraft: draftPath }
  )
  if (finalCheckRaw === null) {
    incomplete.push('终稿审稿失败')
    reviewPassed = false
  } else if (!completeReview(finalCheckRaw)) {
    incomplete.push('终稿审稿结果未覆盖 1–9 项检查，按审稿失败处理')
    reviewPassed = false
  } else {
    const finalCheck = reviewTracker.consume(finalCheckRaw)
    finalReview = finalCheck
    reviewPassed = verdictOf(finalCheck) === 'pass'
    if (!reviewPassed && reviewTracker.capReached()) {
      return await handoffToPm(finalCheck, rounds)
    }
  }
}

// 知识提案只看最终审稿结论，与中间有没有修订完全无关；修订 prompt 不写这个文件。
// 行业工作区（isSector）产出行业知识层草案：论点/指标/议程进本工作区，
// 对成员公司的修改走提案交回 Home（行业观点只把公司标"待复核"，不直接改公司论点）。
let kp = null
if (reviewPassed) {
  kp = await agent(
    isSector
      ? `${base} 阶段 7 知识层草案（行业工作区）：按 PK.2 的 JSON Schema 把本行业的知识层修改建议写到 ${R}/knowledge-revision.json（/* DALTON_CAP:company_wiki */公司 Wiki 保持只读，/* /DALTON_CAP */不直接改 data/）：行业论点进 thesis（支柱/阈值/证据，不写公司目标价）、行业指标进 drivers、行业问题与验证点进 agenda，可含 debate/lessons 与 sector 文档的成员、边界修订；涉及成员公司（${
          related.join(', ') || '见 data/sector.json 的 members'
        }）的修改列为跨公司提案，由 Home 转交对应公司分析师，不在本工作区写 company/management。`
      : `${base} 阶段 7 知识层草案：按 PK.2 的 JSON Schema 将对相关覆盖公司（${
          related.join(', ') || '报告涉及的覆盖公司'
        }）的知识层修改建议（drivers、debate、lessons、agenda）写到 ${R}/knowledge-revision.json（/* DALTON_CAP:company_wiki */公司 Wiki 保持只读，/* /DALTON_CAP */不直接改 data/）。`,
    { agentType: 'general-purpose', label: '知识层草案', phase: '独立审稿与修订', schema: OUT }
  )
}

if (!primaryOnDisk) incomplete.push('一手材料失败')
/* DALTON_CAP:company_wiki|sales_notes|tmtb|funda_ai */if (_runInternalBranch && !internalOnDisk) incomplete.push('内部记忆检索失败')
/* /DALTON_CAP *//* DALTON_CAP:guidepoint */if (_runGuidepointBranch && !guidepointOnDisk) incomplete.push('专家纪要检索失败')
/* /DALTON_CAP */if (cross === null) incomplete.push('交叉验证与盲区失败')
if (!draftOk) incomplete.push('专题写作失败（草稿或其 sha256 缺失/非法）')
if (lang1Failed) incomplete.push('语言审查第 1 轮失败（结果或其 sha256 缺失/非法），未按清单修改')
if (audit === null && draftOk) incomplete.push('数字核验失败')
if (review === null && draftOk) incomplete.push('独立审稿失败')
if (!reviewPassed && !incomplete.length) incomplete.push('审稿未最终通过（无 pass 记录）')
if (reviewPassed && kp === null) incomplete.push('知识层草案失败')

phase('产物核验')
const deliverables = [
  `${R}/plan.md`,
  `${R}/plan.md.language.json`,
  `${R}/primary.md`,
  `${R}/primary.md.language.json`,
/* DALTON_CAP:company_wiki|sales_notes|tmtb|funda_ai */  ...(_runInternalBranch ? [`${R}/internal-memory.md`, `${R}/internal-memory.md.language.json`] : []),
/* /DALTON_CAP *//* DALTON_CAP:guidepoint */  ...(_runGuidepointBranch ? [`${R}/guidepoint.md`, `${R}/guidepoint.md.language.json`] : []),
/* /DALTON_CAP */  `${R}/cross-check.md`,
  `${R}/cross-check.md.language.json`,
  draftPath,
  `${draftPath}.language.json`,
  `${R}/number-audit.md`,
  `${R}/number-audit.md.language.json`,
  `${R}/knowledge-revision.json`,
]
const check =
  !draftOk
    ? null
    : await agent(
        `只读核对以下文件是否存在并计算 sha256（用 bash 的 test -e 与 sha256sum，不写任何文件）：\n${deliverables
          .map((p) => '- ' + p)
          .join('\n')}\n返回 files 字符串数组：存在的文件写 “<路径>|<sha256>”，不存在的只写 “<路径>”（不带竖线）。`,
        { agentType: 'dalton-evidence', label: '产物核验', phase: '产物核验', schema: HASH, checkFiles: false }
      )
const SHA_RE = /^[0-9a-f]{64}$/
const expected = new Set(deliverables)
const reported = new Set()
for (const entry of check && Array.isArray(check.files) ? check.files : []) {
  const bar = entry.indexOf('|')
  const path = bar > 0 ? entry.slice(0, bar) : ''
  const sha = bar > 0 ? entry.slice(bar + 1) : ''
  if (!path || !SHA_RE.test(sha) || !expected.has(path)) {
    incomplete.push(`产物核验返回无效条目：${entry}`)
    continue
  }
  reported.add(path)
}
for (const path of deliverables) {
  if (!reported.has(path)) incomplete.push(`产物缺失或未报哈希：${path}`)
}
if (check === null && draftOk) incomplete.push('产物核验子任务失败')

return {
  ok: draftOk && reviewPassed && incomplete.length === 0,
  draft: draftPath,
  number_audit: audit && `${R}/number-audit.md`,
  review_done: finalReview !== null,
  review_verdict: finalReview && verdictOf(finalReview),
  review_rounds: reviewTracker.count(),
  language_done: draftOk && lang1Sha !== null && lang2Sha !== null,
  revise_rounds: rounds,
  knowledge_revision: kp && `${R}/knowledge-revision.json`,
  missing_clusters: missingClusterIds,
  incomplete,
}
