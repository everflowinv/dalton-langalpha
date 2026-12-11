---
name: dalton-bullbear
description: "梳理个股市场共识、2–3 个核心多空分歧、盈利预测修正轨迹与隐含费用空间、近期催化剂及改判条件。用户想弄清市场对某只股票在争什么、预期差在哪时使用；对话快速版几分钟可完成，若要求完整 v4.2 长稿则启动多阶段深度工作流。"
command: bullbear
depends_on_skills: [dalton-conventions, run-workflow]
---

# Dalton 个股多空讨论（`dalton-bullbear`）

Fund methodology: .agents/skills/dalton-conventions/SKILL.md — read before the first deliverable.
公司认知按 `.agents/skills/dalton-knowledge/SKILL.md` 的读序读（`agent.md` 托管块 → `thesis.md` → `debate.md` → 按需 `drivers.md`、`management.md`、`verdicts.md`、`agenda.md`）；收尾按 `.agents/skills/dalton-agenda/SKILL.md` 的三步。

本 skill 提供两种交付形态，共用同一套买方分析链：**市场共识（price in 了什么）→ 真正的分歧（Top Debates）→ 盈利预测修正地图（含隐含费用空间与敏感度）→ 催化剂与 KPI → 改判条件**：

1. **对话快速版（默认路径）**：PM 问“X 的多空在争什么 / earnings revision / 近期催化剂”且未要求完整文档，或输入 `/bullbear {TICKER}` 时，由主智能体直接在对话中完成取证与判断，不派发 workflow、不跑财务体检和股东回报支线。
2. **v4.2 完整成稿（`bullbear-doc` workflow）**：PM 要求正式多空长稿、或按研究议程需要产出完整 v4.2 文档时，启动 `bullbear-doc` workflow（6 个子任务阶段：准备 → 股东回报支线 → 主稿 → 合并 → 独立审稿 → 修订）。

---

## 一、对话快速版流程（默认，主智能体直接执行）

> **速度原则**：快速版的价值在速度与判断锐度，与 `bullbear-doc` 完整成稿明确拉开详略——正文控制在约 30 行内，每段只给判断与关键数字，论证细节留给完整成稿。不要在快速版里跑 `fincheck.py` 和股东回报支线。

1. **读基金方法论与公司知识层**
   - 读 `.agents/skills/dalton-conventions/SKILL.md`。
   - 按 `.agents/skills/dalton-knowledge/SKILL.md` 读序读取当前工作区的 `agent.md`、`thesis.md`、`debate.md`、`drivers.md`。
   - 读本方模型状态：运行 `python3 .agents/skills/dalton-model/scripts/model_status.py --workspace-dir . --latest-disclosed <最新已披露季度>`（不知道最新已披露季度时省略 --latest-disclosed；读不到模型时照常运行）；模型落后处理见 `.agents/skills/dalton-model/SKILL.md`「运行开头看模型是否落后」，来源标注见 `.agents/skills/dalton-conventions/references/model-standards.md`「本方数字与来源标注」。
   - 若已有历史 `debate.md`，本轮以**增量更新与对比**为主：重点核查哪些 debate 的倾向或置信度发生了变化、原因是什么（新证据 vs 已 price in），禁止忽略旧结论直接覆盖。
   - **首次覆盖时执行叙事收敛（全列 → 删减 → 下挖底层驱动）**：初次覆盖一家公司、知识层尚无 `debate`（分歧档案）时，先把市场上流传的叙事**全部列出**（不加筛选，含互相矛盾的说法）；再**删减到 2–3 个可研究、真正决定价值的驱动变量（driver）**，逐条写明删除理由；每个驱动变量再**往下挖一层底层驱动**，写明观察指标与数据来源。收敛结果作为本轮"主要分歧"段的输入，并写入知识层 `debate` 与 `drivers`（驱动变量档案）初稿；后续季度重估只做增量更新，不再重跑全量收敛。

2. **一致预期与隐含费用空间**
<!-- DALTON_CAP:batch4_connectors -->   - <!-- DALTON_CAP:estimates -->在 PTC（`execute_code`）中调用 `dalton_estimates.consensus(ticker=T)`<!-- DALTON_CAP_ELSE -->通过公开市场数据工具（行情与一致预期接口或 `WebSearch`）<!-- /DALTON_CAP -->，获取本财年（`0y`）与下一财年（`+1y`）EPS、收入一致预期、7/30/90 天 EPS 修正轨迹、近 30 天上调/下调次数，以及近 4 次财报次日涨跌。
<!-- DALTON_CAP_ELSE -->   - <!-- DALTON_CAP:researchdata_bridge -->在 PTC（`execute_code`）中先调一次 `researchdata.catalog()`，再调 `researchdata.finance(route="estimates", ticker=T)`<!-- DALTON_CAP_ELSE -->通过公开市场数据工具（行情与一致预期接口或 `WebSearch`）<!-- /DALTON_CAP -->，获取本财年（`0y`）与下一财年（`+1y`）EPS、收入一致预期、7/30/90 天 EPS 修正轨迹、近 30 天上调/下调次数，以及近 4 次财报次日涨跌。
<!-- /DALTON_CAP -->   - 每次取数将原始 JSON（附 `_meta{route, fetched_at, source}`）存盘到 `data/consensus/<YYYY-MM-DD_HHMM>.json`。
   - 运行隐含费用测算脚本（或调用同名函数）：
     ```bash
     python .agents/skills/dalton-bullbear/scripts/implied_model.py --estimates-json data/consensus/<latest>.json
     ```
     若最近财年存在一次性税项，传入 `--tax <公司指引有效税率>`，得出一致预期隐含税前利润、隐含总费用空间（`implied_total_expenses_bn`）、每 100 亿美元费用的 EPS 敏感度（`eps_per_10bn_expense`）及每 1% 收入的 EPS 敏感度（`eps_per_1pct_revenue`）。

<!-- DALTON_CAP:company_wiki|sales_notes|tmtb|funda_ai -->3. **研究库检索**
   - 对已启用的研究连接器（<!-- DALTON_CAP:sales_notes -->`dalton_sales_notes.search`<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes,tmtb|sales_notes,funda_ai|sales_notes,company_wiki -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->`dalton_tmtb.search`<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb,funda_ai|tmtb,company_wiki -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->`dalton_funda_ai.search`<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai,company_wiki -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:company_wiki -->`dalton_company_wiki.search`<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes|tmtb|funda_ai -->，也可先用 `dalton_research_all.search` 跨库初筛<!-- /DALTON_CAP -->），分别用以下三组关键词各查一次（时间窗默认最近 92 天）：
     1. 公司名 / 股票代码
     2. 核心产品或核心业务名
     3. `"capex"` / `"费用"` / `"指引"` / `"预测"`<!-- DALTON_CAP:sales_notes -->
   - **Sales color 专项规则**：按公司名和代码分别检索，邮件按 `canonical_id` 去重（缺失时依次按 `original_document_id`、`email_id` 去重），研报按 `doc_id` 去重，再用对应连接器的 `read`（或 `dalton_research_all.read`）读取正文（多票日报按 `next_offset` 翻页摘出本公司段落）。按正文里的 sales/trading（销售/交易台）身份声明归类，而非数据库分类（如 `Sector Specialist Commentary`、`TECH SKETCH` 可能归在 `foreign_report` 下）。<!-- /DALTON_CAP --><!-- DALTON_CAP_ELSE -->3. **工作区资料与公开研究检索**
   - 检索工作区既有研究文档，并用 `WebSearch` 按以下三组关键词分别检索公开研究、行业评论与市场报道（时间窗默认最近 92 天）：
     1. 公司名 / 股票代码
     2. 核心产品或核心业务名
     3. `"capex"` / `"费用"` / `"指引"` / `"预测"`<!-- /DALTON_CAP --><!-- DALTON_CAP:wechat_mp -->
   - **公众号文章库（`dalton_wechat_mp`，按需补充）**：可按上述关键词调用 `dalton_wechat_mp.search` 补充检索，引用与来源口径见 `.agents/skills/dalton-conventions/references/evidence-and-sources.md`。<!-- /DALTON_CAP -->

<!-- DALTON_CAP:batch4_connectors --><!-- DALTON_CAP:alphaengine -->4. **AlphaEngine 卖方研报与机构会议检索**
   - 中英文 query 各搜一次（`dalton_alphaengine.search_library(query=..., start=..., end=..., params={"sort": "relevance"})`；若按文档类别过滤，可直接传 `params={"document_categories": [...], "sort": "relevance"}`，或显式调 `dalton_alphaengine.list_filters(params={"filter_type": "document_types", "document_code": "summary"})` 获取细粒度 `type_ids`——注意无参 `list_filters()` 只返回友好 `categories`，不会返回 `type_ids`；时间窗默认近 92 天）。
   - 挑 3–6 篇高相关报告调 `dalton_alphaengine.get_document` 读正文，优先外资行（MS、GS、UBS、JPM、Citi、BofA、Jefferies、Bernstein 等）的财报前瞻与预测调整报告。<!-- DALTON_CAP_ELSE -->4. **公开卖方观点与机构会议检索**
   - 使用 `WebSearch` 与公开财报电话会纪要、投资者日材料及行业评论，中英文 query 各搜一次（时间窗默认近 92 天），重点整理主流机构对财报前瞻与盈利预测调整的核心观点。<!-- /DALTON_CAP -->
<!-- DALTON_CAP_ELSE --><!-- DALTON_CAP:alphaengine -->4. **AlphaEngine 卖方研报与机构会议检索**
   - 中英文 query 各搜一次（`researchdata.research(route="alphaengine", operation="search_library", query=..., start=..., end=..., params={"sort": "relevance"})`；若按文档类别过滤，可直接传 `params={"document_categories": [...], "sort": "relevance"}`，或显式调 `researchdata.research(route="alphaengine", operation="list_filters", params={"filter_type": "document_types", "document_code": "summary"})` 获取细粒度 `type_ids`——注意无参 `list_filters()` 只返回友好 `categories`，不会返回 `type_ids`；时间窗默认近 92 天）。
   - 挑 3–6 篇高相关报告调 `operation="get_document"` 读正文，优先外资行（MS、GS、UBS、JPM、Citi、BofA、Jefferies、Bernstein 等）的财报前瞻与预测调整报告。<!-- DALTON_CAP_ELSE -->4. **公开卖方观点与机构会议检索**
   - 使用 `WebSearch` 与公开财报电话会纪要、投资者日材料及行业评论，中英文 query 各搜一次（时间窗默认近 92 天），重点整理主流机构对财报前瞻与盈利预测调整的核心观点。<!-- /DALTON_CAP -->
<!-- /DALTON_CAP -->   - 若涉及 AI 收入占比、大单 TCV/RPO 或 AI 降本提效，遵循 `references/ai-revenue-rules.md` 核对口径。

5. **一手指引与公告核对**
<!-- DALTON_CAP:batch4_connectors -->   - 美股用 `dalton_sec`（`list_filings`、`search_filing_text`、`read_filing_item`）核对最新 8-K / 10-Q / 10-K 的业绩指引原文与电话会纪要，记录 accession（SEC 申报受理号）与期间；港股与 A 股<!-- DALTON_CAP:cn_hk -->调用 `dalton_cnhk.filings(ticker=CODE_5_OR_6, start=..., end=..., limit=20)`（查不到或需要仅英文版公告时用 `WebSearch` 查 `site:hkexnews.hk`）<!-- DALTON_CAP_ELSE -->通过 `WebSearch` 查披露易（`site:hkexnews.hk`）、巨潮资讯或交易所官网<!-- /DALTON_CAP -->核对最新定期报告与业绩公告原文。港股/A 股核实与复权币种口径、电话会分析师提问口径，取数与写作前先读 `.agents/skills/dalton-conventions/references/evidence-and-sources.md` §6、§12 并按其执行。
<!-- DALTON_CAP_ELSE -->   - <!-- DALTON_CAP:researchdata_bridge -->美股用 `dalton_sec.list_filings` 与 `researchdata.finance(route="sec")` 核对最新 8-K / 10-Q / 10-K 的业绩指引原文与电话会纪要，记录 accession（SEC 申报受理号）与期间；港股与 A 股调用 `researchdata.finance(route="cn-hk", operation="filings", ticker=CODE_5_OR_6, start=..., end=..., limit=20)`（查不到或需要仅英文版公告时用 `WebSearch` 查 `site:hkexnews.hk`）<!-- DALTON_CAP_ELSE -->美股用 `dalton_sec.list_filings` 与 SEC EDGAR 原文核对最新 8-K / 10-Q / 10-K 的业绩指引原文与电话会纪要，记录 accession（SEC 申报受理号）与期间；港股与 A 股通过 `WebSearch` 查披露易（`site:hkexnews.hk`）、巨潮资讯或交易所官网<!-- /DALTON_CAP -->核对最新定期报告与业绩公告原文。港股/A 股核实与复权币种口径、电话会分析师提问口径，取数与写作前先读 `.agents/skills/dalton-conventions/references/evidence-and-sources.md` §6、§12 并按其执行。
<!-- /DALTON_CAP -->
6. **按固定七段结构在对话中回复**（除非 PM 要求写文件，否则直接在对话中输出；写作前先读 `.agents/skills/dalton-conventions/references/risk-reward.md` §2、§4、§6、`.agents/skills/dalton-conventions/references/nonlinear.md` 与 `.agents/skills/dalton-conventions/references/writing.md` §2 并按其执行（涵盖正文中文写法、赔率卡算法、三层保护规则与缺口披露位置）；收尾先调用 `knowledge_update(doc="thesis", dry_run=True)` 查看赔率计算摘要，再正式写入，正文数字与 `thesis` 一致）：

```markdown
**结论**：方向｜确信度｜行动分类与限制变量——一句话给立场与核心依据（正文中文表述按 `.agents/skills/dalton-conventions/references/risk-reward.md` §4 与 `.agents/skills/dalton-conventions/references/writing.md` §2 执行）
**市场叙事与预期门槛**（3–5 行要点）：市场在交易什么；卖方一致预期（Street）/ 买方预期门槛（bogey / whisper）/ 我方判断（House）各自的门槛数字与口径（按 `.agents/skills/dalton-conventions/references/evidence-and-sources.md` §4–§5 与 `.agents/skills/dalton-conventions/references/model-standards.md`「本方数字与来源标注」区分身份；有本方模型时 House 一栏取自 `model_status.py` 输出，没有模型时写明本方数字为「本轮估算」）；附 7/30/90 天修正轨迹与 `implied_model.py` 产出的隐含费用空间（标为「一致预期倒推」）
**主要分歧**（聚焦 2–3 个 debate，最多 3 个，禁止硬凑，每个一行）：分歧变量｜传导路径（仅 EPS / 仅倍数 / 两者）｜Bull 怎么看（带来源）｜Bear 怎么看（带来源）｜我的倾向与置信度（若与上一版不同，写明变化原因）
**赔率卡**：三情景（bear 悲观 / base 基准 / bull 乐观）EPS × 倍数 = 价格带 ＋ 两行测试权重（base 25% / 50%）下的所需胜率与中文四选一裁决（计算规则、边界写法与正文中文规范按 `.agents/skills/dalton-conventions/references/risk-reward.md` §2 执行，仅使用有来源支撑的区间，不编造概率点值；有本方模型时基准情景 EPS 取自本方模型，并在知识层基准情景 `underwriting.states[].calc.sources` 填 `kind="model_cell"` 指向对应 EPS 单元格；没有模型时写明本方数字为「本轮估算」）
**三层保护与失效条件**：生存（资金链 / 融资需求）｜价值（机制与区间）｜路径（跌到价值区之间会发生什么），各一句，并写明保护在什么条件下失效；遵守 `.agents/skills/dalton-conventions/references/risk-reward.md` §6 的硬规则——不输出单一"底价"、回购授权不算托底（只认实际股本缩减）、EPS × 倍数后不得再加全部净现金、SBC（股票期权报酬）只算一次、历史低谷倍数只作价值层输入并写明为何仍适用、融资需求可写"未知"但写未知不得宣称生存保护充分
**非线性四问**：按 `.agents/skills/dalton-conventions/references/nonlinear.md` 四类检查表逐项核对——倍数 regime（定价规则）切换｜业务驱动变量（driver）非线性或凸性｜拥挤持仓 + 催化剂｜反身性；无信号时一行写明"本轮没有可承保的非线性机会"
**投委会四问（含改判条件）、默认前提自检与来源**：投委会四问（每问 1–2 句）——① 什么在改变客户行为和公司的经济性？② 为什么这个解释比竞争解释更可信？③ 市场在哪个环节判断错了？④ 看到什么我会认错（上调与下调改判条件各至少一条）；默认前提自检——结论若仅靠"默认会复苏 / 默认管理层会兑现 / 默认政策会好转 / 默认利润率会回到历史水平 / 默认新业务会成功"支撑，降为低确信或补齐证据；来源——按信源类别（<!-- DALTON_CAP:sales_notes|tmtb|funda_ai -->内部研究库 / <!-- /DALTON_CAP --><!-- DALTON_CAP:company_wiki -->公司 Wiki / <!-- /DALTON_CAP -->卖方研报与点评 / <!-- DALTON_CAP:guidepoint -->专家访谈纪要 / <!-- /DALTON_CAP -->一手披露与一致预期）交代实际材料，未取得数据按 `.agents/skills/dalton-conventions/references/writing.md` §2 第 5 条只写一次
```

7. **收尾：写知识层并询问是否转成稿**
   - 按下方"三、知识层写入与发布规则"先更新 `debate`、`drivers` 并追加 `verdict`（含 `agenda_ops`），最后更新 `thesis`（快速版必做）。
   - 询问 PM 是否需要跑 `bullbear-doc` 生成包含独立股东回报支线与 XBRL 财务体检的 v4.2 完整成稿。

---

## 二、v4.2 完整成稿流程（`bullbear-doc` workflow）

当 PM 要求完整文档、深度多空成稿，或议程自动任务触发完整成稿时：

### 开始前：检查未完成的 run（中断续跑）

- 读 `research/<as_of>-bullbear/.progress.json`（及 `research/` 下其他 `*/.progress.json`），看是否有本 workflow 的 `status` 不是终态（`completed`/`failed`/`cancelled`）的 run。
- 有未完成的 run 时不要新开 run：用**原参数**调用 `RunWorkflow(workflow="bullbear-doc", params={...原参数..., "progress_path": "research/<as_of>-bullbear/.progress.json"}, resume="<.progress.json 里的 run_id>")` 续跑；label、prompt 哈希与产物哈希都一致的已完派发会直接复用，不重复派子任务。若前一次 run 因审稿 `block` 等原因提前停止，补齐问题后同样用**原参数**加 `resume` 重跑（workflow 返回值里已提供 `resume_hint`）。
- 全新启动时也在 `params` 里带上 `"progress_path": "research/<as_of>-bullbear/.progress.json"`，让中断后的 run 可被发现与续跑。

1. **加载 workflow 工具**
   - 用 Read 工具读 `.agents/skills/run-workflow/SKILL.md` 了解 workflow 规范（workflow 启用时，加载本 skill 会自动解锁 `RunWorkflow`）。
   - 读 `.agents/skills/dalton-bullbear/references/v42-structure.md` 与 `references/return-branch.md` 了解产物标准。

2. **启动 `bullbear-doc`**
   - 参数说明：`as_of`（基准日期，`YYYY-MM-DD`）可不传或传 `"latest"`（`RunWorkflow` 会自动取最近一个美股交易日，`resume` 续跑时自动沿用上一 run 的值）。
   - 调用 `RunWorkflow`：
     ```json
     {
       "workflow": "bullbear-doc",
       "params": {
         "ticker": "<TICKER>",
         "company": "<公司名>",
         "market": "US",
         "workspace_dir": "<当前工作区路径>",
         "as_of": "<YYYY-MM-DD 或 latest，可不传>",
         "research_days": 92,
         "prior_draft": "<可选：上一版 bullbear 草稿或发布稿路径>",
         "progress_path": "research/<as_of>-bullbear/.progress.json"
       }
     }
     ```
   - Workflow 内部自动执行 6 个派发阶段：
     - **阶段 1（准备）**：跑 `.agents/skills/dalton-financial-lenses/scripts/anchors.py` 锁定市值与汇率（`anchors.json`）；跑 `.agents/skills/dalton-bullbear/scripts/fincheck.py` 生成资产负债表触发项与 Capex 体检（`fincheck.md`）；存一致预期快照并跑 `implied_model.py`（`consensus.md`，倒推结果标为「一致预期倒推」）；跑 `python3 .agents/skills/dalton-model/scripts/model_status.py --workspace-dir .`（已知最新已披露季度时传 `--latest-disclosed <季度>`）读取本方模型状态（存 `model-status.json`，读不到时照常运行；模型落后处理见 `.agents/skills/dalton-model/SKILL.md`「运行开头看模型是否落后」）；锁定价格锚（`price.md`）。
     - **阶段 2（股东回报支线）**：按 `references/return-branch.md` 与 `return_score.py` 产出第一节（`return.md`，≤40 行）、第九节附录（`return_appendix.md`，≤30 行）与 5 条摘要（`return_summary.md`）。
     - **阶段 3（主稿）**：按 `references/v42-structure.md` 和 `templates/bullbear.md` 撰写 `main.md`，跑 `scripts/bb_check.py` 修到 0 WARN。
     - **阶段 4（合并与审稿）**：把 `return.md` 插入 `<!-- INSERT:return -->`、`return_appendix.md` 插入 `<!-- INSERT:return_appendix -->`，生成 `drafts/<as_of>-bullbear.md`，复跑 `bb_check.py` 到 0 WARN，并派 `dalton-reviewer` 独立审稿（含核查“`## 引用` 表存在且每个 `[引用N]` / `[回报引用N]` 都能在表里找到”）。
     - **阶段 5（修订）**：按审稿意见处理全部 `must_fix`（必改项）与可改的 `nice_to_have`（可选改进项），复跑 `bb_check.py` 确认 0 WARN（单次运行内最多 2 轮修订→复审、终审封顶 3 轮；第 3 轮仍未通过时写 `research/<as_of>-bullbear/review-open-items.md` 并以交 PM 结束，主智能体**不要再续跑**，向用户报告剩余问题）。
   - **Workflow 不可用时的降级路径**：
     - **`workflow.enabled` 已关闭**（工具列表不含 `RunWorkflow`）：主智能体手工按阶段 1 到 5 执行并输出 `drafts/<as_of>-bullbear.md`。草稿及本次产出中其他给人读的 `.md` 笔记均须完成两轮语言审查（细则、不审文件范围与可选 `check_draft` 见 `dalton-publish`），顺序不可颠倒：成稿后先运行 `check_language(draft_path="drafts/<as_of>-bullbear.md", round=1)` 并按清单改语言，再首次派 `dalton-reviewer` 审稿；修订定稿后运行 `check_language(draft_path="drafts/<as_of>-bullbear.md", round=2)` 并按清单改语言。若尚未取得结论为 `pass`（通过）的审稿，或当前草稿与最近一次 `pass` 审稿时的草稿不同（无论是按审稿意见修订，还是第 2 轮语言审查改了字），均须重新计算哈希并重新派 `dalton-reviewer` 审稿，覆盖 `review.json`；仅当最近一次审稿已为 `pass` 且草稿哈希未变时无需重审。每次派 `dalton-reviewer` 前，先计算被审草稿的 SHA-256 哈希写入派发提示词，再将返回的审稿 JSON（含 `verdict`〔审稿结论：`pass` 通过 / `revise` 需修订 / `block` 不得发布〕、`summary`、`items` 逐项覆盖 1–9 项检查、`must_fix`、`nice_to_have`，若有 `files` 随回复保存，审稿人不回填哈希）原样保存到 `research/<as_of>-bullbear/review.json`，并写入 `draft_sha256` 字段。收尾调用 `dalton_check_done(workflow="bullbear-doc", params={"ticker": "<TICKER>", "workspace_dir": "<当前工作区路径>", "as_of": "<as_of>", "manual": true})`（省略 `run_id`），由该工具核对 `review.json` 中的审稿结果。
     - **否则**（`workflow.enabled` 未关闭）：`RunWorkflow` 不在工具列表时，先用 **Read 工具**（不要用 Bash `cat`）读 `.agents/skills/run-workflow/SKILL.md` 后重试；仍没有就停下，告诉 PM「RunWorkflow 不可用」，不要自行手动派发 Task 子智能体代跑。

3. **主智能体核查与收尾**
   - 检查 `drafts/<as_of>-bullbear.md` 是否存在，运行 `python .agents/skills/dalton-bullbear/scripts/bb_check.py drafts/<as_of>-bullbear.md` 确认 0 WARN。确认文末 `## 引用` 表存在且每个 `[引用N]` / `[回报引用N]` 都能在表里找到（每行合并写出核验目标与括号内来源说明，形如 `[引用1]: evidence:E-20261023-01 （行情｜Yahoo Finance｜价格与一致预期快照｜{DATE}｜data/consensus/...）`）。
   - 可选调用 `check_draft(draft_path="drafts/<as_of>-bullbear.md")` 查看数字核验反馈（草稿期不阻断）。
   - 执行下方知识层写入（第三节第 1–4 步）。
   - **汇报完成前必须过完成契约**：调用 `dalton_check_done(workflow="bullbear-doc", run_id=<`research/<as_of>-bullbear/.progress.json` 里的 run_id>, params={"ticker": "<TICKER>", "workspace_dir": "<当前工作区路径>", "as_of": "<as_of>"})`（走手动降级路径、没有 run 时不传 `run_id`，调用 `dalton_check_done(workflow="bullbear-doc", params={"ticker": "<TICKER>", "workspace_dir": "<当前工作区路径>", "as_of": "<as_of>", "manual": true})`，审稿结论按 `research/<as_of>-bullbear/review.json` 核对）；`done=false` 时按 `missing` 先补齐再查（缺文件补文件、`bb_check` 修到 0 WARN、知识层缺 source=tool 新版本就 `knowledge_update`、check_draft 用了旧草稿就对最终稿重跑），补不了的缺项只能汇报"未完成"并列出缺项，不得汇报"完成"。
   - 完成契约通过后，向 PM 汇报核心判断、各 Debate 倾向变化及审稿结论；如需正式发布，按第三节第 5 步执行。

---

## 三、知识层写入与发布规则（主智能体收尾必做）

无论快速版还是完整成稿，结束时均由主智能体按 `.agents/skills/dalton-knowledge/SKILL.md` 与 `.agents/skills/dalton-agenda/SKILL.md` 写入知识层（子智能体无 `knowledge_*` 工具）：

1. **`knowledge_update(doc="thesis")`**（快速版与完整成稿收尾均必做；**调用顺序硬约束**：因 `thesis` 需校验跨文档引用 `debate_ids` 与 `trigger_refs`，**必须先执行下方第 2、3、4 步将 `debate`、`drivers` 与 `agenda`（或 `agenda_ops`）落库，最后再写 `thesis`**；写 `thesis` 时先传 `dry_run=True` 查看赔率计算摘要，确认无误后再传 `dry_run=False` 正式提交，对话回复或报告正文的赔率卡数字与 `thesis` 保持一致，不另算一套；完整字段路径、枚举值与过检 JSON 样例统一见 `.agents/skills/dalton-knowledge/references/structured-write-example.md`）
   - **`house_view`（我方观点）**：必填 `stance`（方向：`long` 看多 / `short` 看空 / `neutral` 中性 / `no_view` 暂不表态四选一；`pass` 不是 `stance` 的取值）、`conviction`（确信度：`high` 高 / `medium` 中 / `low` 低 / `none` 无，`none` 仅用于 `no_view`，上限遵守 `.agents/skills/dalton-conventions/references/risk-reward.md` §6）、`actionability`（行动分类：`act_now` / `wait_price` / `wait_evidence` / `pass`）、`binding_constraint`（限制变量：`none`〔仅 `act_now`〕/ `price` / `evidence` / `timing` / `downside_path` / `implementation`）、`horizon_months`（期限月数，1–60）、`flip_conditions`（双向改判条件：`upgrade_if` 与 `downgrade_if` 两个非空字符串，`long`/`short`/`neutral` 时两边均须填写具体指标、数字阈值、观察窗口与动作）、`summary`（一句话方向结论与核心理由）、`updated_at`（更新时间）；`wait_price` 必填 `entry_band`（买点价带，含 `lo`、`hi`），`wait_evidence` 必填 `trigger_refs`（指向 `agenda` 中带明确到期日的待验证事项或唤醒条件 ID，必须先写入 `agenda` 再写 `thesis`）；`no_view` 时 `actionability` 填 `"pass"`，并必填 `missing`（缺失信息数组）与 30 天内的 `review_by`；可选 `variant_perception`、`position_suggestion`、`target`（仅指向已登记模型单元格时使用）。
   - **`underwriting`（赔率卡与三层保护）**：`stance` 为 `long` / `short` / `neutral` 时必填三情景 `states`（`bear` / `base` / `bull` 三项，每项含 `name`、`condition`、`calc`〔`method="eps_pe"` 填 `eps`、`multiple`、`basis`、`period`、`sources`，或 `method="reference"` 填 `price_range`、`ref`〕、每股股东现金回报 `cash_return_per_share`、关联 `debate_ids`）、基准股价 `anchor`（`price`、`currency`、`price_at`、`source`）、可选有来源支撑的 `weight_bounds`（`bear`、`base`、`bull`、`rationale`、`sources`）、三层保护 `protection`（`survival`、`needs_financing`、`value`、`value_range`、`path`、`failure`；空头在 `underwriting` 顶层填 `borrow_cost_annual` 与逼空压力情景 `stress`）、胜率裁决数组 `breakeven_verdict`（每项含 `side`、`b_row`、`verdict`〔`clearly_above` / `around` / `below` / `cannot_judge`〕、`basis` 与 `debate_ids`；`neutral` 时数组须同时包含 `side="long"` 与 `side="short"` 的条目）、`scenario_version`（改动 `anchor`/`states`/`weight_bounds` 时递增）与 `hurdles`（门槛参数快照）。
   - **`market_view`（市场观点）**：写入 `summary`（市场正在交易的主叙事）、`observations`（预期观察列表，每项含主张 `claim`、来源身份 `who`、日期 `as_of`、来源引用 `sources` 与置信度 `confidence`）、可选 `figures`（含 `metric`、`period`、`value`、`unit`、`label`）与 `positioning`（持仓拥挤度：`crowded_long` / `balanced` / `crowded_short` / `unknown`）。

2. **`knowledge_update(doc="debate")`**
   - 每个 Debate 写入一条结构化记录：分歧变量、多方论据（Bull）、空方论据（Bear）、双方最强反驳、我的判断（立场与置信度）、依赖假设、改判条件、来源引用。
   - 若某条 Debate 的倾向或置信度相比旧版发生变化，使用 `set` 操作更新并在 `reason` 中写明变化原因（服务端自动在 `debates[].history` 保留旧值与原因）。

3. **`knowledge_update(doc="drivers")`**
   - 将 §4（Earnings revision map）识别出的核心驱动变量与 EPS/收入敏感度、§5（Catalyst & KPI）的 3–5 个跟踪 KPI 及 bull/bear 区间写入 `drivers`（新读数用 `append`）。

4. **`knowledge_append_verdict`**
   - `trigger.kind`：PM 发起填 `"manual"`，议程触发填 `"agenda"`。
   - `verdict`：对照上一版 debate 与 thesis 给出正式五词结论之一（`NO_CHANGE` / `THESIS_STRENGTHENED` / `THESIS_WEAKENED` / `THESIS_BROKEN` / `NEW_THESIS`）。
   - `agenda_ops`：把 §5 的催化剂写入 `watch.events`，把改判条件写入 `next_validations`。

5. **发布（`publish_report`）**
   - 对话快速版不发布。
   - 完整成稿默认保存在 `drafts/<as_of>-bullbear.md`；当 PM 要求正式发布时，调用 `publish_report(draft_path="drafts/<as_of>-bullbear.md", title="...", kind="bullbear", slug="...")`。

---

## 四、本 Skill 目录文件

- `references/v42-structure.md`：v4.2 完整成稿章节结构、写作与引用规则、信源检索细则。
- `references/return-branch.md`：股东回报支线（第一节 ≤40 行、第九节附录 ≤30 行、5 条摘要）规则。
- `references/ai-revenue-rules.md`：AI 收入口径（已确认收入 vs ARR vs TCV/RPO）与 AI 提效费用核查规则。
- `templates/bullbear.md`：v4.2 中文成稿 Markdown 模板（含 `<!-- INSERT:return -->` 与 `<!-- INSERT:return_appendix -->`）。
- `scripts/bb_check.py`：v4.2 机械格式检查与支线合并脚本。
- `scripts/fincheck.py`：基于 `dalton_sec` / SEC XBRL companyfacts 的资产负债表大额/跳变科目与 Capex 强度体检脚本。
- `scripts/implied_model.py`：一致预期隐含税前利润、隐含总费用空间与 EPS 敏感度测算脚本。
