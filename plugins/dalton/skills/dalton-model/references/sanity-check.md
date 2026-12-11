# 对照一致预期与卖方预测

目的：先独立完成本方驱动建模，再对照市场一致预期（consensus）与卖方预测，找出核心差异及其来源，据此决定修正自身驱动假设，或保留判断并写明具体理由。

## 1. 先独立建模，再取数与隔离落格

- **顺序原则**：先依据一手财报、管理层指引与研究认知设定分部与费用驱动假设，由公式算出本方收入、利润与 EPS（每股收益），再获取外部一致预期做对照。外部一致预期作为独立参考快照写入对照区，本方预测结果格与驱动公式始终与外部快照格保持隔离。
<!-- DALTON_CAP:batch4_connectors -->- <!-- DALTON_CAP:estimates|researchdata_bridge -->**一致预期**：在 `execute_code`（Python 代码执行工具）中调用 `dalton_estimates.consensus(ticker=T)`，取本季、下季、本财年、下一财年的收入和 EPS（每股收益），以及分析师人数、高低区间。按指标逐个看 `field_status` 和数值：某个指标缺失不影响使用其他指标。返回里的 `implied_model` 是由一致预期 EPS 反推的利润（税率默认取最近一季），引用时仅标为「由一致预期 EPS 折算」作参考；营业利润和净利润预期另查卖方报告，模型税率保持独立假设。<!-- DALTON_CAP_ELSE -->**一致预期**：在 `execute_code`（Python 代码执行工具）中调用公开行情工具 `yf_analysis.get_revenue_estimates` 和 `yf_analysis.get_earnings_estimates`，取本季、下季、本财年、下一财年的收入和 EPS（每股收益），以及分析师人数、高低区间；可用时补充 `fundamentals.get_analyst_estimates`。<!-- /DALTON_CAP -->
- **更远的年份、营业利润、净利润、分部数据**：通常只能从卖方报告或卖方模型里取，往往只有个别卖方。找卖方报告：<!-- DALTON_CAP:alphaengine -->用 `dalton_alphaengine.search_library(...)` 按公司名检索近期卖方报告（查阅 `.agents/tools/docs/dalton_alphaengine/` 确认参数）；<!-- DALTON_CAP_ELSE -->用 `WebSearch` 检索公开的卖方观点和报告摘要，或使用用户上传到工作区的卖方报告；<!-- /DALTON_CAP -->在对照表「来源类型」列填「个别卖方（机构名与日期）」；未查到时「外部预期」列留空，在「差异说明」列写「无公开预期」。
<!-- DALTON_CAP_ELSE -->- <!-- DALTON_CAP:researchdata_bridge -->**一致预期**：在 `execute_code`（Python 代码执行工具）中先调 `researchdata.catalog()`，再调 `researchdata.finance(route="estimates", ticker=T)`，取本季、下季、本财年、下一财年的收入和 EPS（每股收益），以及分析师人数、高低区间。按指标逐个看 `field_status` 和数值：某个指标缺失不影响使用其他指标。返回里的 `implied_model` 是由一致预期 EPS 反推的利润（税率默认取最近一季），引用时仅标为「由一致预期 EPS 折算」作参考；营业利润和净利润预期另查卖方报告，模型税率保持独立假设。<!-- DALTON_CAP_ELSE -->**一致预期**：在 `execute_code`（Python 代码执行工具）中调用公开行情工具 `yf_analysis.get_revenue_estimates` 和 `yf_analysis.get_earnings_estimates`，取本季、下季、本财年、下一财年的收入和 EPS（每股收益），以及分析师人数、高低区间；可用时补充 `fundamentals.get_analyst_estimates`。<!-- /DALTON_CAP -->
- **更远的年份、营业利润、净利润、分部数据**：通常只能从卖方报告或卖方模型里取，往往只有个别卖方。找卖方报告：<!-- DALTON_CAP:alphaengine -->用 `researchdata.research(route="alphaengine", ...)` 按公司名检索近期卖方报告（先查 `catalog(route="alphaengine")` 确认参数）；<!-- DALTON_CAP_ELSE -->用 `WebSearch` 检索公开的卖方观点和报告摘要，或使用用户上传到工作区的卖方报告；<!-- /DALTON_CAP -->在对照表「来源类型」列填「个别卖方（机构名与日期）」；未查到时「外部预期」列留空，在「差异说明」列写「无公开预期」。
<!-- /DALTON_CAP -->- **先对齐口径再比较**：核对财年截止日（对应到模型的具体期间列）、币种、会计口径（报表 GAAP / IFRS〔公认会计准则 / 国际财务报告准则〕还是调整后 Non-GAAP〔非公认会计准则〕；模型缺同口径时，先沿用公司调节表的 SBC〔股权激励费用〕、摊销、投资损益等增设口径换算行）、每股还是每 ADS（美国存托股），以及外部数据是否已反映最新财报；换算对齐后再算差异，无法核实口径的在「差异说明」列注明。
- 原始数据存到 `data/consensus/<YYYY-MM-DD_HHMM>.json`，对照表里写明来源和取数日期。
- **换成比对文件**：脚本按下面的格式读取，期间和量级以文件写明的为准。取数工具返回的「本季 / 下季 / 本财年 / 下一财年」这类相对期间，由你按模型的财年和最近一次财报日期换成模型列上的期间；金额量级按来源说明写明。存为 `data/consensus/<YYYY-MM-DD_HHMM>_items.json`，`write-snapshot` 与 `diff` 都用这个文件：
  ```json
  {"source_type": "来源名称", "as_of_date": "YYYY-MM-DD",
   "basis": {"currency": "USD", "unit_scale": 1000000},
   "items": [
     {"period": "FY2026E", "metric": "Total Revenue", "consensus": 52300, "low": 51000, "high": 53800, "numberOfAnalysts": 41},
     {"period": "4Q26E", "metric": "Diluted EPS", "consensus": 0.71, "eps_type": "diluted", "share_basis": "ordinary"}
   ]}
  ```
  - `period` 与模型表头写法一致（如 `FY2026E`、`4Q26E`）；`basis.unit_scale` 写本文件金额的量级（百万元填 `1000000`，原币单位填 `1`），单项不同的在该项里写 `unit_scale`。
  - EPS 写明 `eps_type`（稀释 `diluted` 或基本 `basic`）和 `share_basis`（每股 `ordinary`，每 ADS `ads`）。
  - 期间或量级写不清的项，脚本标为「缺证据」并跳过阈值判断；差异报告里把原因写进「差异说明」。
- **确认模型单位声明**：模型单位待确认时，先运行 `python3 .agents/skills/dalton-model/scripts/model_basis.py show --model <候选模型路径> --ticker <TICKER>` 查看表头文字与收入行量级证据，按证据用 `model_basis.py declare --workspace <工作区> --ticker <TICKER> --sheet <工作表> --currency <币种> --unit-scale <量级>` 声明后再比对。

## 2. 写入独立快照区并生成差异表

- **写入快照区**：运行 `python3 .agents/skills/dalton-model/scripts/model_consensus.py write-snapshot --model <候选模型路径> --ticker <TICKER> --consensus data/consensus/<文件名>_items.json --coord-map <R>/model_dump/coord_map.json`（原模型已有对照区则沿用其位置，新建模型写入 `vs Consensus` 独立快照区）：

| 期间 | 指标 | 我们 | 外部预期 | 差异 | 主要卖方区间/代表值（可选） | 来源类型 | 差异说明 |
|---|---|---|---|---|---|---|---|

- 「我们」列用公式引用主模型结果格，「外部预期」列填蓝字无底色输入值（`role="external_input"`，属于独立快照区），「差异」列写公式计算；来源类型统一填「市场一致预期」「个别卖方（注明机构与日期）」或「由一致预期 EPS 折算」。
- **生成差异报告**：运行 `python3 .agents/skills/dalton-model/scripts/model_consensus.py diff --model <候选模型路径> --ticker <TICKER> --research-dir <R> --consensus data/consensus/<文件名>_items.json`，在免语言审查目录 `<R>/model_dump/` 生成绑定当前模型哈希的 `consensus-diff.md` 与 `consensus-diff.json`。每次改模重算后（含报告审稿触发的联动改模），按最新模型哈希重新运行 `diff` 刷新差异表。
- 差异按指标选表示方法：金额类用差额和百分比；利润率用百分点；每股指标用每股差额；接近盈亏平衡或由盈转亏时（营业利润率或净利率绝对值低于 `3.0%`）改按利润率绝对差额（默认阈值 `±150bp`）判定并写明盈利方向。同一张一致预期对照表内，每股收益的季度行与年度行统一采用同一种股本口径（优先与模型本身的口径一致）；若同时列示普通股与 ADS 口径，分设两行并在行标签写明单位（如「EPS（每 ADS）」「EPS（每股）」）。

## 3. 差异阈值、返工复核与理由说明

- **默认复核阈值**：营业总收入 `±5.0%`、利润与稀释 EPS `±10.0%`（近盈亏平衡按利润率 `±150bp`，主要分部收入参考 `±8.0%`，关键期间费用率参考 `±200bp`）；用户点名的指标一律按重大差异处理。
- **拆源复核**：逐项拆到分部、驱动假设（量、价、take rate〔货币化率〕、利润率）、费用、利息或股本，以及口径差异。
- **返工调整或保留判断**（超阈值时执行 1 次返工复核）：
  - 发现自身假设遗漏或口径有误（漏算费用、口径混用、季节性偏差）→ 只修改底层驱动假设格，通过 `model_edit.py` 重算并刷新差异表；
  - 允许与一致预期存在差异，有可核实的新信息（一手数据、渠道调研、对管理层指引的独立解读）支持本方判断时保留判断，并在对照表「差异说明」列及 `README & Changelog` 为每项超阈值差异写明具体原因；常见依据包括：
    - 业绩会刚上调或下调指引，一致预期仍在滞后更新中；
    - 高频跟踪数据已反映最新经营变化，一致预期仍停留在旧口径或调整前的预期；
  - 暂时无法完全验证 → 写明最可能的分歧来源，以及哪个假设变化多少能够解释该差距。
- 「差异说明」列登记的理由由 `model_consensus.py diff` 写进 `consensus-diff.json`；其他技能通过 `model_status.py` 读到同一句理由，日常报告直接引用。

## 4. 跨模型对账

跨模型对账的做法和命令见 `.agents/skills/dalton-model/SKILL.md`「对账模型」小节。
