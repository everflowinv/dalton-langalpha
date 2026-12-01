# AI 收入口径与 AI 提效核查规则（`ai-revenue-rules.md`）

当个股多空争论（Bull / Bear Discussion）涉及 **AI 商业化收入、大额云/算力/数据合同、AI 工具变现** 或 **管理层声称 AI 带来降本提效/利润率提升** 时，必须执行本文件的口径核查与证据拆解，禁止把不同会计与业务口径混为一谈。

---

## 一、AI 收入口径区分：已确认收入 vs ARR vs TCV / RPO

1. **同句标明口径身份**
   - 当核心判断、市场共识或 Debate 正文并列提及“AI 收入占比”与“大单/合作金额”时，必须在**同一句话内**明确区分：
     - **已确认收入（Recognized Revenue）**：当期损益表已确认的 GAAP 收入（标明季度或财年，如 `2Q26`、`FY2025`）。
     - **年化经常性收入（ARR / Annualized Run-Rate）**：按期末时点或某月度年化的运行速率，不等于当期或当年已实现收入。
     - **多年合同总值（TCV / Total Contract Value）或剩余履约义务（RPO / Remaining Performance Obligations）**：多年期框架或承诺总额，尚未确认为当期收入。
   - **核对合同用途范围**：若大额合同同时涵盖传统云/软件/硬件与 AI 服务，而公司未披露合同内的 AI / 非 AI 金额拆分，必须在摘要与正文的**同一句写明“合同未拆分 AI 与非 AI 金额”**，不得将整个 TCV 暗示为纯 AI 收入贡献。

2. **Filing 全文穿透核查（产品名与合作方名）**
<!-- DALTON_CAP:batch4_connectors -->   - 使用 `dalton_sec`（`search_filing_text`、`read_filing_item`、`list_filings`、`get_company_facts`） 在最新 10-K / 10-Q / 20-F 全文中分别检索**具体 AI 产品名称**与**披露的合作方名称**，回读收入确认（Revenue Recognition）、关联交易（Related Party Transactions）、分部报告（Segment Reporting）及承诺与或有事项（Commitments and Contingencies）附注。
<!-- DALTON_CAP_ELSE -->   - 使用<!-- DALTON_CAP:researchdata_bridge --> `researchdata.finance(route="sec", operation="search-text", ...)` 及 `read-item`<!-- DALTON_CAP_ELSE --> `dalton_sec`（`list_filings`、`get_company_facts`）与 SEC EDGAR 公告原文检索<!-- /DALTON_CAP --> 在最新 10-K / 10-Q / 20-F 全文中分别检索**具体 AI 产品名称**与**披露的合作方名称**，回读收入确认（Revenue Recognition）、关联交易（Related Party Transactions）、分部报告（Segment Reporting）及承诺与或有事项（Commitments and Contingencies）附注。
<!-- /DALTON_CAP -->   - 逐项核实并记录进证据底稿，再与管理层在电话会上的“多年锁定 / 强劲需求”说法对照：
     1. **不可撤销 RPO（Non-cancellable RPO）** vs 可随时缩减的意向性额度；
     2. **退出 / 终止 / 续选条款（Termination / Opt-out / Renewal Clauses）**：客户是否有权无罚金提前终止或将额度转作他用；
     3. **付款主体与关联关系**：付款方是否为公司参股/被投企业（循环收入风险）；
     4. **结算方式**：全额现金结算，还是包含股权/算力抵扣（Cash vs. Equity / Compute Credits Settlement）；
     5. **双向付款与使用权安排**：公司在确认该客户收入的同时，是否向该客户采购模型 API、算力或承诺保底分成。
   - **诚实记录缺口**：若仅查阅了业绩新闻稿或摘要表而未查附注正文，写“本轮未取得附注细节”，严禁写成“公司未披露”。

---

## 二、AI 用量向收入传导的核查链条

讨论 AI 工具、Copilot、Agent 或数据产品的用量（Usage / Tokens / Queries）能否转化为收入上修时，必须核对以下五步传导瓶颈：

1. **现有授权扩容 vs 新增付费单价**：高用量是包含在原有订阅包内（免费附赠以保留存），还是触发了更高档位席位（Seat Tier Upgrade）或按量计费（Consumption / Overages）？
2. **收入确认时点**：按月度/季度实际消耗确认，还是按年度合同平均摊销？
3. **客户 IT 预算来源**：来自新增 AI 专项预算，还是挤占客户原有的软件/广告/服务采购预算（左右手互搏）？
4. **交付与实施瓶颈**：企业客户是否存在数据治理、安全合规或系统集成周期长导致 POC（概念验证）无法转产的瓶颈？
5. **分部毛利率同口径复算**：按同期间、同会计口径复算 AI / 数据相关分部的毛利率，并查阅云基础设施成本、模型训练/推理摊销和内部软件资本化（Capitalized Internal-Use Software）附注。**集团整体毛利率改善不能直接替代 AI 产品毛利率改善的证据**。

---

## 三、“AI 提效”与费用增速核查规则

当多方（Bull）或管理层以“经营费用低增速”或“营业利润率提升”作为 **AI 内部提效（AI Efficiency / Cost Savings）** 的论据时，主笔在采信前必须完成以下三步复算：

1. **重算两年同口径 GAAP 与 Non-GAAP 费用增速**
   - 调取最近两年同期的 GAAP 与 Non-GAAP 调节表（Reconciliation），分别计算两种口径下的研发、销售、管理费用增速及营业利润率变化。
   - **剔除基数扭曲**：单列上年同期是否存在大额诉讼和解、重组遣散费、商誉减值或一次性加速摊销导致的基数虚高（高基数带来的表观费用低增速不等于 AI 提效）。

2. **区分“平台迁移 / 架构切换节省”与“AI 提效”**
   - 核对公司在同一期间是否完成了云架构迁移、自研芯片替代、数据中心折旧年限延长（Useful Life Extension）或停止低毛利业务。
   - 将架构迁移省下的第三方云/软件许可费用、折旧会计估计变更带来的利润释放，与真正的 AI 研发/客服/运营人力替代分开量化。

3. **服务与外包业务的计费模式检验**
   - 若公司包含 IT 服务、咨询或外包业务，核查合同是**按工时计费（Time & Materials, T&M）**还是**固定总价（Fixed-Price / Outcome-Based）**：
     - 固定总价合同下，AI 省工时会提升毛利率；
     - 按工时计费合同下，AI 减少工时可能直接导致可计费收入（Billable Hours）缩水。必须分别判断其对收入端和利润率端的净影响。
