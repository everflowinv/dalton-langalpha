---
name: dalton-earnings-flash
description: "在财报发布后快速产出业绩快讯：对比头条业绩与上季增速、关键 KPI、指引变化、电话会 Q&A 要点、卖方初评与交易台反馈，并对照前瞻给出事件五词初判。刚出财报、用户急需知道业绩成色与初步结论时使用；几分钟内可完成。"
command: dalton-earnings-flash
depends_on_skills: [dalton-conventions, dalton-model]
supersedes_upstream: [earnings-analysis]
---

# Dalton 财报快讯（`dalton-earnings-flash`）

Fund methodology: .agents/skills/dalton-conventions/SKILL.md — read before the first deliverable.
公司认知按 `.agents/skills/dalton-knowledge/SKILL.md` 的读序读（`agent.md` 托管块 → `thesis.md` → `debate.md` → 按需 `drivers.md`、`management.md`、`verdicts.md`、`agenda.md`）；收尾按 `.agents/skills/dalton-agenda/SKILL.md` 的三步。

---

## 目标与定位

在公司财报发布后数小时内（由 `dalton-earnings-calendar` 建立的 `t0` 自动任务在 `release_time + N` 小时触发，或由分析师手动触发），向 PM 交付一份结构固定、零幻觉的**财报快讯**（落盘至 `research/<D>-flash-<季度>.md` 并直接推送）：
- 第一时间给出头条业绩、上一季同比对比、关键经营 KPI、指引变化、电话会 Q&A 核心要点、卖方初评与 sales 交易台反馈；
- 对照前瞻预测文件 `predictions.json` 给出 3–5 条初步核对结论；
- 给出事件五词结论**初判**（写入 `verdicts.md`），并确保次日 T+1 深度链自动任务（`tp1`）就绪。

> **注意**：快讯写入 `research/<D>-flash-<季度>.md` 并在对话中直接输出（外部通知由 Dalton 通知模块按用户的<!-- DALTON_CAP:channel_feishu -->飞书<!-- DALTON_CAP_ELSE -->通知<!-- /DALTON_CAP -->开关统一处理），**不进 `drafts/`**，也不调 `publish_report`。多公司同日发布时，每家公司独立输出完整一块。

---

## 12 步必做流程

### Step 1：确认报告期间、读取事前冻结门槛与三期对比基线
- 核实最新发布的财年与财季标签（沿用公司自身命名，如 `FY26Q3`，严格区分财季与自然季）。
- **先读事前冻结条目（`frozen_pre_event=true`）**：读取工作区 `data/debate.json`（`debate.md`）各分歧 `debates[].expectations[]` 中本次财报事件（`event_id`）对应的 `frozen_pre_event == true` 冻结条目，以及 `research/` 下最新的 `preview-<季度>/predictions.json`，锁定财报前已冻结的买方 bogey / 我方预期门槛与卖方一致预期。**严禁拿财报发布后（`published_at >= t0` 或 `acquired_at >= t0`）的卖方点评或 sales 邮件去倒推或改写事前预期门槛**；若财报前未冻结某项买方 bogey，写明“无事前冻结买方门槛”，只比较实际 vs Street。
- **看本方模型**：运行 `python3 .agents/skills/dalton-model/scripts/model_status.py --workspace-dir . --latest-disclosed <最新已披露季度>`（即本次财季）。返回的 `has_model`（是否有可读的登记模型）为 `true`、`lagging`（模型实际值是否落后于最新已披露季度）为 `true` 时，照常引用现有版本的本方数字，写明「<最新已披露季度> 实际值待更新」；业绩后更新由 Step 11 确认的次日深度链完成。
- 准备三组对比期间：**当季（Current Quarter）、上一季（Prior Quarter）、去年同期（Year-Ago Quarter）**。
<!-- DALTON_CAP:batch4_connectors -->- 若美股正式 `10-Q` / `10-K` 尚未提交，使用财报 `8-K EX-99.1`（外国私人发行人用 `6-K` 业绩附件）；港股与 A 股使用<!-- DALTON_CAP:cn_hk --> `dalton_cnhk.filings(ticker=CODE_5_OR_6, start=..., end=..., limit=20)` 调取的巨潮资讯（cninfo）定期报告/业绩公告或港交所披露易（HKEXnews）官方业绩公告<!-- DALTON_CAP_ELSE -->通过 `WebSearch` 检索港交所披露易（`site:hkexnews.hk`）或巨潮资讯（cninfo）获取的法定定期报告与官方业绩公告<!-- /DALTON_CAP -->，并在 `## 来源` 中明确注明。

### Step 2：一手披露先行（含上一季同比与上次指引）
- **美股（含 ADR）**：通过 `dalton_sec`（`list_filings`、`get_filing_attachments`、`read_filing_item`）及公司 IR 页面获取当季财报新闻稿（Earnings Release）、财务补充表（Financial Supplement）和演示稿（Investor Presentation）。
<!-- DALTON_CAP:cn_hk -->- **港股与 A 股（`dalton_cnhk`）**：
  1. 在 PTC 中调用 `dalton_cnhk.filings(ticker=CODE_5_OR_6, start=SEARCH_START, end=min(SEARCH_END, TODAY), limit=20)`（`end` 不得晚于当天 `TODAY`；港股传 5 位零填充纯数字如 `"00700"`，A 股传 6 位纯数字如 `"600519"`，不带 `.HK`/`.SS`/`.SZ` 后缀），获取当季及上一季的定期报告、业绩公告、业绩快报/预告原文与 `pdf_link`；若港股披露易（HKEXnews）公告未被 `dalton_cnhk.filings` 覆盖，必须使用 `WebSearch` 检索披露易（`site:hkexnews.hk`）及公司 IR 页面并核对公告原文链接。
  2. 可按单一意图分别调用 `dalton_cnhk.ask(query=f"{code_or_name} 利润表", limit=20)`（港股查 `f"{code_or_name} 港股利润表"`）或 `query=f"{code_or_name} 业绩快报"` 提取平台财务摘要作为初值线索，但**所有核心财务数字与分部/KPI 数据必须回法定公告原文核实**，并严格核对报表币种（`CNY`/`HKD`/`USD`）与会计准则口径（IFRS / CAS / Non-IFRS；完整细则见 `.agents/skills/dalton-conventions/references/evidence-and-sources.md` §12）。<!-- DALTON_CAP_ELSE -->- **港股与 A 股**：
  1. 通过 `WebSearch` 检索港交所披露易（`site:hkexnews.hk`）、巨潮资讯（cninfo）及公司 IR 页面，获取当季及上一季的定期报告、业绩公告或业绩快报原文链接。
  2. **所有核心财务数字与分部/KPI 数据必须回法定公告原文核实**，并严格核对报表币种（`CNY`/`HKD`/`USD`）与会计准则口径（IFRS / CAS / Non-IFRS；完整细则见 `.agents/skills/dalton-conventions/references/evidence-and-sources.md` §12）。<!-- /DALTON_CAP -->
<!-- DALTON_CAP_ELSE -->- 若美股正式 `10-Q` / `10-K` 尚未提交，使用财报 `8-K EX-99.1`（外国私人发行人用 `6-K` 业绩附件）；港股与 A 股使用<!-- DALTON_CAP:researchdata_bridge --> `researchdata.finance(route="cn-hk", operation="filings", ticker=CODE_5_OR_6, start=..., end=..., limit=20)` 调取的巨潮资讯（cninfo）定期报告/业绩公告或港交所披露易（HKEXnews）官方业绩公告<!-- DALTON_CAP_ELSE -->通过 `WebSearch` 检索港交所披露易（`site:hkexnews.hk`）或巨潮资讯（cninfo）获取的法定定期报告与官方业绩公告<!-- /DALTON_CAP -->，并在 `## 来源` 中明确注明。

### Step 2：一手披露先行（含上一季同比与上次指引）
- **美股（含 ADR）**：通过 `dalton_sec.list_filings`<!-- DALTON_CAP:researchdata_bridge --> / `researchdata.finance(route="sec")`<!-- /DALTON_CAP --> 及公司 IR 页面获取当季财报新闻稿（Earnings Release）、财务补充表（Financial Supplement）和演示稿（Investor Presentation）。
<!-- DALTON_CAP:researchdata_bridge -->- **港股与 A 股（`route="cn-hk"`）**：
  1. 在 PTC 中调用 `researchdata.finance(route="cn-hk", operation="filings", ticker=CODE_5_OR_6, start=SEARCH_START, end=min(SEARCH_END, TODAY), limit=20)`（`end` 不得晚于当天 `TODAY`；港股传 5 位零填充纯数字如 `"00700"`，A 股传 6 位纯数字如 `"600519"`，不带 `.HK`/`.SS`/`.SZ` 后缀），获取当季及上一季的定期报告、业绩公告、业绩快报/预告原文与 `pdf_link`；若港股披露易（HKEXnews）公告未被 `cn-hk` 的 `filings` 覆盖，必须使用 `WebSearch` 检索披露易（`site:hkexnews.hk`）及公司 IR 页面并核对公告原文链接。
  2. 可按单一意图分别调用 `researchdata.finance(route="cn-hk", operation="ask", query=f"{code_or_name} 利润表", limit=20)`（港股查 `f"{code_or_name} 港股利润表"`）或 `query=f"{code_or_name} 业绩快报"` 提取平台财务摘要作为初值线索，但**所有核心财务数字与分部/KPI 数据必须回法定公告原文核实**，并严格核对报表币种（`CNY`/`HKD`/`USD`）与会计准则口径（IFRS / CAS / Non-IFRS；完整细则见 `.agents/skills/dalton-conventions/references/evidence-and-sources.md` §12）。<!-- DALTON_CAP_ELSE -->- **港股与 A 股**：
  1. 通过 `WebSearch` 检索港交所披露易（`site:hkexnews.hk`）、巨潮资讯（cninfo）及公司 IR 页面，获取当季及上一季的定期报告、业绩公告或业绩快报原文链接。
  2. **所有核心财务数字与分部/KPI 数据必须回法定公告原文核实**，并严格核对报表币种（`CNY`/`HKD`/`USD`）与会计准则口径（IFRS / CAS / Non-IFRS；完整细则见 `.agents/skills/dalton-conventions/references/evidence-and-sources.md` §12）。<!-- /DALTON_CAP -->
<!-- /DALTON_CAP -->- **强制调取上一季财报新闻稿、公告或电话会**：提取**上一季报告的同比增速（prior-quarter YoY）**与**上一季发布的本季/全年官方指引**。**严禁拿本季环比（QoQ）冒充“上一季同比增速”**，也严禁凭卖方转述代替上次官方指引。

### Step 3：电话会全文与 Q&A 提炼
<!-- DALTON_CAP:batch4_connectors --><!-- DALTON_CAP:alphaengine -->- 调用 `dalton_alphaengine.transcript(ticker=T, limit=2)` 定位本次财报电话会（定位时必须核对每条候选的日期 `date`/`publish_time`、`kind`（区分官方业绩电话会 `company_call` 与券商回访 `broker_callback`）以及返回的 `coverage`：单次最多扫 10 页×50 条；若 `coverage.complete=false`，表示有界扫描未穷尽——零命中只能视为“本次有界检索未命中”而非无匹配，即使有候选也不能保证已拿到期间最新一场，需把 `coverage.continuation_params` 交给 `dalton_alphaengine.search_library(...)` 续查或缩小 `start`/`end` 窗口，切勿把 `continuation_params` 传回 `transcript`），确认目标 `doc_id` 后用 `dalton_alphaengine.get_document(params={"doc_id": ..., "content_field": "auto", "offset": 0, "max_chars": 30000})` 按 `offset` / `next_offset` 分页读完全文（`doc_id` 必须保留完整字符串含 `_inst_` 后缀；`content_field` 仅接受 `"auto"|"original_text"|"content"|"digest"|"digest_cn"|"main_point"|"question_answer"` 各字段独立分页——若所选字段为空且返回 `warning` 与 `available_content_fields`，按映射改读有字符数的合法字段如 `original_text`、`digest` 或 `question_answer`，同一分页序列必须固定同一 `content_field` 按 `next_offset` 续读直到 `complete=true` 或 `next_offset` 为空，并核对 `content_sha256`）。<!-- DALTON_CAP_ELSE -->- 通过公司 IR 页面、SEC 归档或 `WebSearch` 获取本次财报电话会全文纪要（区分官方业绩电话会与第三方摘要），完整阅读管理层开场陈述与问答（Q&A）部分。<!-- /DALTON_CAP -->
<!-- DALTON_CAP_ELSE --><!-- DALTON_CAP:alphaengine -->- 调用 `researchdata.research(route="transcript", ticker=T, limit=2)` 定位本次财报电话会（定位时必须核对每条候选的日期 `date`/`publish_time`、`kind`（区分官方业绩电话会 `company_call` 与券商回访 `broker_callback`）以及返回的 `coverage`：单次最多扫 10 页×50 条；若 `coverage.complete=false`，表示有界扫描未穷尽——零命中只能视为“本次有界检索未命中”而非无匹配，即使有候选也不能保证已拿到期间最新一场，需把 `coverage.continuation_params` 交给 `researchdata.research(route="alphaengine", operation="search_library", ...)` 续查或缩小 `start`/`end` 窗口，切勿把 `continuation_params` 传回 `transcript`），确认目标 `doc_id` 后用 `researchdata.research(route="alphaengine", operation="get_document", params={"doc_id": ..., "content_field": "auto", "offset": 0, "max_chars": 30000})` 按 `offset` / `next_offset` 分页读完全文（`doc_id` 必须保留完整字符串含 `_inst_` 后缀；`content_field` 仅接受 `"auto"|"original_text"|"content"|"digest"|"digest_cn"|"main_point"|"question_answer"` 各字段独立分页——若所选字段为空且返回 `warning` 与 `available_content_fields`，按映射改读有字符数的合法字段如 `original_text`、`digest` 或 `question_answer`，同一分页序列必须固定同一 `content_field` 按 `next_offset` 续读直到 `complete=true` 或 `next_offset` 为空，并核对 `content_sha256`）。<!-- DALTON_CAP_ELSE -->- 通过公司 IR 页面、SEC 归档或 `WebSearch` 获取本次财报电话会全文纪要（区分官方业绩电话会与第三方摘要），完整阅读管理层开场陈述与问答（Q&A）部分。<!-- /DALTON_CAP -->
<!-- /DALTON_CAP -->- **`Q&A takeaways` 只从电话会 Q&A 部分提取**（提炼 5–10 个最有决策价值的管理层回答，每个话题 1–2 句，不把开场白塞进 Q&A）。
- **逐级降级规则**：若触发时刻电话会全文尚未入库，依次退到公司 IR（投资者关系）Webcast（网络直播）回放、8-K 预备发言稿（Prepared Remarks）；缺口披露位置写作前先读 `.agents/skills/dalton-conventions/references/writing.md` §2 第 5 条并按其执行。

### Step 4：卖方初评与独立研究点评（事后材料只进“反应分解”）
<!-- DALTON_CAP:batch4_connectors --><!-- DALTON_CAP:alphaengine -->- 调用 `dalton_alphaengine.search_library(...)` 按公司名和 ticker 检索财报后报告（类别：`sell_side`、`sell_side_comment`、`sell_side_report`、`domestic_report`、`foreign_report`）。<!-- DALTON_CAP_ELSE -->- 使用 `WebSearch` 按公司名和 ticker 检索财报后主流卖方初评、大行观点摘要与权威财经报道。<!-- /DALTON_CAP -->
<!-- DALTON_CAP_ELSE --><!-- DALTON_CAP:alphaengine -->- 调用 `researchdata.research(route="alphaengine", operation="search_library", ...)` 按公司名和 ticker 检索财报后报告（类别：`sell_side`、`sell_side_comment`、`sell_side_report`、`domestic_report`、`foreign_report`）。<!-- DALTON_CAP_ELSE -->- 使用 `WebSearch` 按公司名和 ticker 检索财报后主流卖方初评、大行观点摘要与权威财经报道。<!-- /DALTON_CAP -->
<!-- /DALTON_CAP -->- **时间窗严格限定为 `[官方发布时刻 T0, 触发时刻]`**，**严格排除财报前瞻（preview）**；记录每份采用报告的机构名、标题、发布日期与 `doc_id`。
- **事后材料隔离铁律**：所有 `published_at >= t0` 或 `acquired_at >= t0` 的事后材料（卖方初评、sales 盘后反馈、独立研究点评）**只能进入“反应分解”（卖方初评与市场反应分解），严禁用来重构或冒充财报前的买方 bogey / 事前预期门槛**。
<!-- DALTON_CAP:funda_ai|tmtb -->- 同时间窗检索 <!-- DALTON_CAP:funda_ai -->`FUNDA AI`（`dalton_funda_ai.search`）<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai,tmtb -->与 <!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->`TMTB`（`dalton_tmtb.search`）<!-- /DALTON_CAP -->：若有信息增量，在**卖方初评（反应分解）**下单独列为“**独立研究点评（仅有增量时）**”，标明来源身份，**绝不计入卖方一致预期或券商预测修正区间/中位数**。<!-- DALTON_CAP_ELSE -->- 同时间窗通过 `WebSearch` 检索高质量公开独立研究点评：若有信息增量，在**卖方初评（反应分解）**下单独列为“**独立研究点评（仅有增量时）**”，标明来源身份，**绝不计入卖方一致预期或券商预测修正区间/中位数**。<!-- /DALTON_CAP -->

### Step 5：Sales 与投资者反馈（严格时间窗与匿名纪律）
<!-- DALTON_CAP:sales_notes -->- 调用 `dalton_sales_notes.search(query=..., start=..., end=..., params={"layer": "raw"})` 检索时间窗 **`[T0, 触发时刻)`**（或发布后 24 小时内，`T0` 为官方财报发布时间戳）。
- **合格标准**：只采纳包含机构销售台或买方客户真实反应、反复追问的问题、持仓/资金流观察、多空交锋、盈利质量看法的原始邮件；排除已在 AlphaEngine 覆盖的正式研报、纯新闻摘抄与会议通知。<!-- DALTON_CAP_ELSE -->- 通过 `WebSearch` 检索时间窗 **`[T0, 触发时刻)`**（或发布后 24 小时内，`T0` 为官方财报发布时间戳）内公开可查的机构点评与投资者讨论反馈。
- **合格标准**：只采纳包含机构或投资者真实反应、高频追问、持仓观察、多空交锋与盈利质量看法的可靠来源；排除纯新闻复读与会议通知。<!-- /DALTON_CAP -->
- **去重与匿名**：按邮件线程去重，**严禁点名终端买方客户身份**，统一注明为“单方反馈（非市场共识）”，不得升级为卖方共识。
- **空结果与失败区分**：
  - 若检索完成但无合格反馈：**直接省略 `Sales/Investor feedback` 整行（禁止写“未找到”或留空行）**；
  - 若渠道/工具报错无法访问：写作前先读 `.agents/skills/dalton-conventions/references/writing.md` §2 第 5 条与 `.agents/skills/dalton-conventions/references/evidence-and-sources.md` §7 并按其执行，将数据缺口和取数失败与空结果区分披露。

### Step 6：按行业选择核心经营 KPI
- 按 [`references/kpi-packs.md`](references/kpi-packs.md) 及公司自身披露核心指标，选取 **3–6 个关键经营 KPI**，列出当季绝对值、同比（YoY）、环比（QoQ）及**上一季同比增速**，并指出 1–2 个决定本季盈利质量的驱动项。
- 若公司变更 KPI 定义或分部披露结构，必须显式标注**可比性断点（comparability break）**。

### Step 7：对账与双基准比较（“实际 vs Street”与“实际 vs 冻结门槛”）
- **分别比较两把尺子**：
  1. **实际 vs Street（财报前卖方一致预期快照）**：`beat/miss = 实际值 / 财报前一致预期 - 1`，继续使用财报前快照做事件对账（不拿财报后修正数回填 beat/miss），且**仅在实际值与一致预期处于完全相同的会计口径（GAAP vs Non-GAAP/Adjusted）和同一币种时计算**；
  2. **实际 vs 冻结门槛（事前 `frozen_pre_event=true` 锁定门槛）**：将实际值与财报前在 `debate`（`frozen_pre_event=true`）及 `predictions.json` 中冻结的买方 bogey / 我方门槛单独对比（同口径下算差值或百分比；若事前未冻结买方数字门槛，显式写“无事前冻结买方门槛”，严禁拿事后报告里的说法补填）。
- **亏损或零附近分母**：当指标为亏损、负 EPS 或分母接近 0 时，只报**绝对差额**（或利润率 bps 差额），禁止报告误导性百分比。
- **指引对比**：
  - **指引 Beat/Miss**：用本次指引**中点（midpoint）**分别对比同口径卖方一致预期与事前冻结门槛，并同时保留完整指引区间；
  - **指引修正（Revision）**：用本次新指引区间/中点对比**上一季财报给出的官方指引**；未提供指引写“未提供（not guided）”。
- **一次性项目、EPS 质量结论与冲突处理**：解释重大一次性损益，若其改变 beat 解读则同时列出 GAAP 与 Adjusted EPS，并在 `Key headline numbers` 末尾给出一句 **EPS 质量结论**（说明超预期来自核心经营还是税率/回购/一次性项，无异常写“盈利质量无实质异常”）；不同来源数字冲突时，**实际值一律以监管 filing 为准**，单家券商预测以该机构最新日期研报为准，并如实说明冲突。

### Step 8：最新股价与远期估值计算
- 取分析时点最近一个完整常规交易日收盘价（**普通未复权收盘价**，注明日期、币种、交易所与来源；yfinance 仅用于核对日期明确的市场价格，严禁作财报财务数据源）。
- **具名财年远期 P/E**：`最新收盘价 / 卖方财报后修正 EPS`（使用财报后最新预期按本财年、下一财年等具名财年分别计算，与 Step 7 的财报前事件对账快照分开，同财年、同 GAAP/Adjusted 口径，遵循 `.agents/skills/dalton-conventions/references/model-standards.md` §8）。
- 多家可比卖方已出修正时，给出本财年与下一财年收入/EPS 修正前后数值、百分比幅度，以及对应远期 P/E 的**区间与中位数**；**严禁把 GAAP 与 Adjusted EPS 混算或求平均**；负 EPS 标为 `NM`。
- **快讯时点兜底**：若快讯触发时卖方模型修正尚未发布，明确写“**卖方修正未出，次日深度点评补**”，禁止用财报前旧预测冒充财报后修正。

### Step 9：事前冻结门槛与前瞻要点对照
- 读取工作区 `data/debate.json` 中 `frozen_pre_event=true` 的冻结条目与 `research/` 下最新的 `preview-<季度>/predictions.json`（及 `drafts/` 下对应的前瞻稿），挑选最重要的 **3–5 条预测**（如总营收、核心利润/EPS、下季指引、最关键 KPI 与核心 debate），在快讯末尾给出“**事前冻结门槛与前瞻要点对照**”：**每条分别写出“实际 vs Street”与“实际 vs 冻结门槛”**（完整逐条对账表在次日深度链 `dalton-earnings-deep` 中生成）。

### Step 10：事件五词结论、当日 `underwriting` 更新与知识层写入
- **快讯正文必须交代叙事演进还是定价切换**：说明这次是沿着旧叙事线性演进，还是叙事 / 倍数 regime（市场给这类资产的定价规则）出现了切换迹象（若出现切换迹象，点名是本季哪个数字或指引变化触发、指向升级还是降级；不要固定堆叠“初判 + 可能在切换 + 待确认证据”套话；检查方法见 `.agents/skills/dalton-conventions/references/nonlinear.md`）。
- **当天更新 `thesis.underwriting` 或在 `verdict.rationale` 记录暂不更新理由**：
  - 若当季结果或新指引已足以修正三情景 EPS/倍数区间、基准股价 `anchor` 或三层保护，当天调用 `knowledge_update(doc="thesis", ...)`（先 `dry_run=True` 看赔率摘要，再正式写入）更新 `thesis.underwriting` 与 `thesis.house_view`；
  - 若因正式 `10-Q` 分部细表未出、或需待次日 T+1 深度链（`dalton-earnings-deep`）完成三表模型重算后再改三情景价带，**当日不更新赔率卡的具体理由及次日更新计划写进机器字段 `verdict.rationale`，快讯正文只写一句赔率结论（如“赔率卡维持前值”或更新后的结论），不在正文展开不更新的过程理由**（正文写“赔率卡”，不写 `underwriting` 字段名）。
- 给出事件五词结论（由次日深度链终判，快讯正文直接给出当前判断，不固定加“初判”或逐行写“初步判定”）：
  - JSON 正式词形：`NO_CHANGE` / `THESIS_STRENGTHENED` / `THESIS_WEAKENED` / `THESIS_BROKEN` / `NEW_THESIS`
  - 快讯正文中文短标签、个人推送卡片用词及正文可读性规范，写作前先读 `.agents/skills/dalton-conventions/references/event-verdicts.md` §1、`.agents/skills/dalton-conventions/SKILL.md` §8 与 `.agents/skills/dalton-conventions/references/writing.md` §2 并按其执行（提到支柱或分歧时直接写出具体内容）。
- 调用 `knowledge_append_verdict` 写入本轮结论（`trigger.kind="earnings"`，`trigger.ref` 填 `<dalton_wake>` 的 `t0` 信号 id 或 `"manual"`，附上 `payoff_assessment`），并在 `agenda_ops` 中保留次日深度链与前瞻完整对账待办。

### Step 11：确认或补建 T+1 深度链自动任务
- 检查本工作区 `.agents/user/automations/dalton-<t>-earn-<period>-tp1.json`（T+1 交易日 20:00 当地市场时区）是否已由 `dalton-earnings-calendar` 建立、处于激活状态（`"active"`）且时间正确。
- 若该文件不存在或时间有误（针对 Core 公司或 PM 要求深度跟踪的公司），立即按 `.agents/skills/dalton-earnings-calendar/SKILL.md` 里的 `tp1` 模板在本工作区直接写文件补建（分析师对本工作区 `dalton-*` 自动任务有常设授权，无需询问 PM）。
- Step 1 的 `lagging` 为 `true`、而本工作区最终没有次日深度链任务时，按 `.agents/skills/dalton-model/SKILL.md`「运行开头看模型是否落后」写一条模型待办。

### Step 12：交付前 14 项数据质量门自检（Data-Quality Gate）

落盘 `research/<D>-flash-<季度>.md` 与推送前，必须逐项核对以下 14 条，全部通过方可交付：

1. [ ] **财季标签一致**：正文的财季标签与监管 filing、电话会标题完全一致；
2. [ ] **当轮实时溯源**：所有时间敏感数字均可追溯至本轮实时检索到的材料；
3. [ ] **上一季同比齐全**：头条指标与核心经营 KPI 均列出了**上一季同比增速**（未用环比替代）；
4. [ ] **Beat/Miss 口径对齐**：`beat/miss` 百分比仅在同口径（GAAP/Adjusted）、同币种下计算，亏损/零分母已改用绝对差额；
5. [ ] **指引对比基准真实**：指引修正对比的是上一季真实发布的官方指引，而非分析师事后记忆；
6. [ ] **Q&A 纯净度**：`Q&A takeaways` 全部来自电话会 Q&A 部分，未混入管理层开场白；
7. [ ] **排除事前前瞻**：未将财报前发布的 preview 误标为财报后卖方初评；
8. [ ] <!-- DALTON_CAP:sales_notes -->**Sales 时间窗精确**：`dalton_sales_notes` 检索严格遵循 `[T0, 触发时刻)` 原始时间戳<!-- DALTON_CAP_ELSE -->**事后反馈时间窗精确**：财报后市场与投资者反馈检索严格遵循 `[T0, 触发时刻)` 时间戳<!-- /DALTON_CAP -->；
9. [ ] **Sales 反馈合规**：凡纳入的 sales/投资者反馈均可追溯至本轮读取的原邮件、注明为“单方反馈（非市场共识）”、隐去了终端客户身份、未升级为市场共识；
10. [ ] **无空反馈占位**：当 sales 检索无合格内容时，已完整省略该 bullet，未出现空的反馈行或“未找到”字样；
11. [ ] **预测修正不混口径**：卖方盈利预测修正未混杂不同财年、不同币种或 GAAP 与 Adjusted 口径；
12. [ ] **估值与价格核验**：最新股价（未复权常规收盘价）与远期 P/E 通过币种、ADR 换算比与股本类别核验；
13. [ ] **缺失数据显式标注**：未披露或尚未入库的数据均已显式注明（如“未提供”、“卖方修正未出，次日深度点评补”），零脑补推断；
14. [ ] **来源可追溯**：按 `.agents/skills/dalton-conventions/references/writing.md` §2 第 2 条核对文末 `## 来源` 节，每行先写可读来源说明，行末附 URL、accession（SEC 申报受理号）或文档编号。

### 收尾门禁：汇报完成前必须过完成契约（`dalton_check_done`）

- **推送稿两轮语言审查与原样回复**：写作前先读 `.agents/skills/dalton-conventions/SKILL.md` §8 与 `.agents/skills/dalton-conventions/references/writing.md` §2 第 5 条并按其执行（个人推送卡片写作要求、用词对照表与缺口披露位置，其中 `## 结论` 用一两句话说清业绩与指引结果及对我们看法的影响），将推送正文写入 `research/push/<D>-earnings-flash-<季度>.md` 并完成两轮 `check_language`，最后回复与该推送稿逐字相同。
- 快讯落盘 `research/<D>-flash-<季度>.md`、写完 verdict 与推送稿两轮语言审查之后、推送 PM 之前，调用 `dalton_check_done(workflow="dalton-earnings-flash", params={"ticker": ..., "quarter": ..., "as_of": "<本稿 D>"})`（`<D>` 统一用财报发布的美东业务日，与快讯文件名一致；新近度按本轮运行开始时间核对，跨美东零点的自动唤醒不会因此误判）。
- **用户指定文件名时传 `note_path`**：用户点名了交付文件名（如 `research/2026-10-30-update-FY26Q4.md` 一类的 update 稿）时，`params` 加 `"note_path": "<实际文件名>"`（必须是当前工作区 `research/` 下的 `.md`），完成契约改按该实际路径核对；不传则默认核对 `research/<D>-flash-<季度>.md`。既不要为过检查另写一份默认名文件，也不要改掉用户指定的文件名。
- `done=false` 时按 `missing` 先补齐再查（快讯文件缺失或过小就补齐、verdict 未写或 `trigger.kind` 不是 `earnings` 就 `knowledge_append_verdict`、推送稿语言审查缺轮次或第 2 轮哈希对不上就补跑 `check_language`）；补不了的缺项只能汇报“未完成”并列出缺项与原因，不得汇报“完成”。

---

## 输出模板

按 [`templates/flash.md`](templates/flash.md) 写入 `research/<D>-flash-<季度>.md`，并在当前对话输出相同正文（外部通知由 Dalton 通知模块按用户的<!-- DALTON_CAP:channel_feishu -->飞书<!-- DALTON_CAP_ELSE -->通知<!-- /DALTON_CAP -->开关统一处理）。
