---
name: dalton-company-background
description: "产出事实与观点分离的九节文字公司基本面速览，不跑重型工作流，几分钟内完成；只需一页 pptx 概览卡片且不给观点时用 dalton-company-profile。"
command: dalton-company-background
depends_on_skills: [dalton-conventions]
---

# dalton-company-background — 公司背景速览（PS.3）

Fund methodology: .agents/skills/dalton-conventions/SKILL.md — read before the first deliverable.
公司认知按 `.agents/skills/dalton-knowledge/SKILL.md` 的读序读（`agent.md` 托管块 → `thesis.md` → `debate.md` → 按需 `drivers.md`、`management.md`、`verdicts.md`、`agenda.md`）；收尾按 `.agents/skills/dalton-agenda/SKILL.md` 的三步。

## 1. 触发与定位

当用户要求“快速了解 `<TICKER>` 背景 / 给我一页 `<TICKER>` 基本面速览 / 新公司先看一眼”（不触发完整初次覆盖 workflow）时使用本技能。

- **定位**：一页看清公司“是什么、靠什么赚钱、财务体量、市场给什么价、核心看点与风险”。
- **硬边界**：前 6 节（定位、分部、年度、季度、资产负债表、市场数据）**只写事实，不写观点判断**；第 7 节（商业模式与竞争）写结构化特征；观点与待验证问题集中放在第 8 节（核心看点）与第 9 节（核心风险）。
- **与 `dalton-initial-coverage` 的关系**：本技能是单次快速背景扫描（不启动多分支 `RunWorkflow`），产出写入公司空间 `drafts/<YYYY-MM-DD>-background.md`。若后续升级为初次覆盖，本技能产出可直接作为 Stage 0 输入。

---

## 2. 数据源优先级与核验纪律
<!-- DALTON_CAP:batch4_connectors -->
1. **上市公司（美股 / 港股 / A 股 / 日欧股）**：
   - **美股**：优先调用 `dalton_sec`（`list_filings`、`get_company_facts`、`search_filing_text`、`read_filing_item`）读取最新 10-K / 20-F 与最近 4 个季度 10-Q / 6-K / 8-K。
<!-- DALTON_CAP:cn_hk -->   - **港股与 A 股（`dalton_cnhk`）**：
     1. 先按单一意图分别调用 `dalton_cnhk.ask(query=..., limit=50)`（港股传 5 位零填充纯数字如 `"00700"` 或中文简称，A 股传 6 位纯数字如 `"600519"` 或中文简称）提取利润表（`query=f"{code_or_name} 港股利润表"` / `f"{code_or_name} 利润表"`）、资产负债表（`query=f"{code_or_name} 港股资产负债表"` / `f"{code_or_name} 资产负债表"`）、现金流量表（`query=f"{code_or_name} 港股现金流"` / `f"{code_or_name} 现金流"`）、主营业务构成（`query=f"{code_or_name} 主营构成"`）、十大股东（`query=f"{code_or_name} 十大股东"`）、分红（`query=f"{code_or_name} 分红"`）、回购（`query=f"{code_or_name} 回购"`）与 AH 溢价（`query="AH溢价"`）初值。
     2. **平台财务表属二手数据、仅作初值线索**：第 2–5 节的核心财务数字必须调用 `dalton_cnhk.filings(ticker=CODE_5_OR_6, start=..., end=TODAY, limit=20)`（`end` 不得晚于当天 `TODAY`）查阅巨潮资讯（cninfo）近 3 年年报与近 4 期定期报告/业绩公告 PDF（`pdf_link`）原文核实；查不到，或者需要仅英文版的公告时，再用 `WebSearch` 查 `site:hkexnews.hk`。<!-- DALTON_CAP_ELSE -->   - **港股与 A 股**：
     1. 通过 `WebSearch` 与公开披露平台（港交所披露易 `site:hkexnews.hk`、巨潮资讯 cninfo 及公司 IR 官网）查阅近 3 年年报与近 4 期定期报告/业绩公告原文，提取利润表、资产负债表、现金流量表、主营业务构成、主要股东及分红回购数据。
     2. 公开行情与财务汇总表仅作初值参考，第 2–5 节的核心财务数字必须回法定定期报告与业绩公告原文核实。<!-- /DALTON_CAP -->
   - **行情、估值与复权/币种核对**：行情、市值、EV、估值倍数、一致预期优先调用 <!-- DALTON_CAP:estimates|cn_hk --><!-- DALTON_CAP:estimates -->`dalton_estimates.consensus`<!-- /DALTON_CAP --><!-- DALTON_CAP:estimates,cn_hk --> / <!-- /DALTON_CAP --><!-- DALTON_CAP:cn_hk -->`dalton_cnhk`<!-- /DALTON_CAP --> 或 `market_data`<!-- DALTON_CAP_ELSE -->`market_data` 与公开行情/一致预期数据源<!-- /DALTON_CAP -->；港股与 A 股必须核对前/后复权口径、分红派息、拆股合股以及交易币种（如 `HKD`）与报表币种（如 `CNY`）的汇率折算。
<!-- DALTON_CAP_ELSE -->
1. **上市公司（美股 / 港股 / A 股 / 日欧股）**：
   - **美股**：优先调用 `dalton_sec`（`list_filings`、`get_company_facts`）<!-- DALTON_CAP:researchdata_bridge -->与 `researchdata.finance(route="sec")` <!-- DALTON_CAP_ELSE -->及 SEC EDGAR 原文<!-- /DALTON_CAP -->读取最新 10-K / 20-F 与最近 4 个季度 10-Q / 6-K / 8-K。
<!-- DALTON_CAP:researchdata_bridge -->   - **港股与 A 股（`route="cn-hk"`）**：
     1. 先按单一意图分别调用 `researchdata.finance(route="cn-hk", operation="ask", query=..., limit=50)`（港股传 5 位零填充纯数字如 `"00700"` 或中文简称，A 股传 6 位纯数字如 `"600519"` 或中文简称）提取利润表（`query=f"{code_or_name} 港股利润表"` / `f"{code_or_name} 利润表"`）、资产负债表（`query=f"{code_or_name} 港股资产负债表"` / `f"{code_or_name} 资产负债表"`）、现金流量表（`query=f"{code_or_name} 港股现金流"` / `f"{code_or_name} 现金流"`）、主营业务构成（`query=f"{code_or_name} 主营构成"`）、十大股东（`query=f"{code_or_name} 十大股东"`）、分红（`query=f"{code_or_name} 分红"`）、回购（`query=f"{code_or_name} 回购"`）与 AH 溢价（`query="AH溢价"`）初值。
     2. **平台财务表属二手数据、仅作初值线索**：第 2–5 节的核心财务数字必须调用 `researchdata.finance(route="cn-hk", operation="filings", ticker=CODE_5_OR_6, start=..., end=TODAY, limit=20)`（`end` 不得晚于当天 `TODAY`）查阅巨潮资讯（cninfo）近 3 年年报与近 4 期定期报告/业绩公告 PDF（`pdf_link`）原文核实；查不到，或者需要仅英文版的公告时，再用 `WebSearch` 查 `site:hkexnews.hk`。<!-- DALTON_CAP_ELSE -->   - **港股与 A 股**：
     1. 通过 `WebSearch` 与公开披露平台（港交所披露易 `site:hkexnews.hk`、巨潮资讯 cninfo 及公司 IR 官网）查阅近 3 年年报与近 4 期定期报告/业绩公告原文，提取利润表、资产负债表、现金流量表、主营业务构成、主要股东及分红回购数据。
     2. 公开行情与财务汇总表仅作初值参考，第 2–5 节的核心财务数字必须回法定定期报告与业绩公告原文核实。<!-- /DALTON_CAP -->
   - **行情、估值与复权/币种核对**：行情、市值、EV、估值倍数、一致预期优先调用 <!-- DALTON_CAP:researchdata_bridge -->`researchdata`（`finance` 的 `route="estimates"` / `route="cn-hk"`）或 `market_data`<!-- DALTON_CAP_ELSE -->`market_data` 与公开行情/一致预期数据源<!-- /DALTON_CAP -->；港股与 A 股必须核对前/后复权口径、分红派息、拆股合股以及交易币种（如 `HKD`）与报表币种（如 `CNY`）的汇率折算。
<!-- /DALTON_CAP -->2. **未上市 / 拟上市公司**：
   - 优先读取招股书（S-1 / F-1 / 港交所聆讯后资料集）、官方新闻稿与权威第三方数据源。
3. **单位与币种锁死**：
   - 全文货币单位、财年截止月（如 FY 截至 1 月 31 日）、会计口径（GAAP / Non-GAAP / IFRS）必须在表头或首段显式注明。
   - **跨表锁死**：分部收入之和必须等于公司总收入（若有未分配/抵消项须单列一行说明，不得静默差额）。

---

## 3. 固定 9 节产出结构

产出文件写入 `drafts/<YYYY-MM-DD>-background.md`（参照 `templates/background.md`），必须严格包含以下 9 节，顺序与标题不可删改：

1. **一句话定位**：成立时间、总部、主营业务、核心客户群、行业地位、上市地点与代码。
2. **核心业务构成**：按最新财年（及最新季度）拆分各业务分部收入、占比、YoY 增速、分部利润率（如有披露）及核心驱动一句话说明。分部加总必须对齐总收入。
3. **年度营收与盈利趋势（最近 3 个已审计财年）**：一张 Markdown 表格，包含：营业收入、YoY、毛利率、营业利润（率）、GAAP 净利润（率）、Non-GAAP 净利润（率）、经营现金流（CFO）、CapEx、自由现金流（FCF）。
4. **最近 4 个报告季度**：一张 Markdown 表格，包含最近 4 个单季度的营业收入、YoY、QoQ、毛利率、营业利润率、GAAP / Non-GAAP 净利润（或 EPS）及关键经营 KPI。
5. **资产负债表关键数据**：最新报告期末的现金及短期投资、总债务（短债+长债）、净现金 /（净负债）、应收账款、存货、商誉及无形资产、总资产、总负债、股东权益。
6. **市场数据**：最新股价、总股本（稀释后）、总市值、企业价值（EV）、52 周高低点、近 3 个月日均成交额（ADTV）、TTM 与 NTM 估值倍数（P/E、EV/EBITDA 或 EV/Sales）、主要股东/管理层持股（如有）。
7. **商业模式与竞争**：收费模式（订阅 / 交易抽成 / 硬件一次性 / 授权等）、客户粘性与转换成本、定价权、主要竞争对手（2–4 家）及核心份额/差异化对比。
8. **核心看点（2–4 条）**：未来 12–24 个月最关键的业务增长点、经营杠杆或资本配置催化剂（每条须附可验证指标与验证时间窗）。
9. **核心风险（2–4 条）**：最可能破坏基本面或估值的结构性/周期性风险（每条须附观察信号）。

文末附 **`## 引用`**，集中列出全文 `[引用N]`（一手财报精确到表格/页码，行情标注提取日期，与正文一一对应）。

---

## 4. 质量门禁（交付前自检 6 项）

在写入 `drafts/<YYYY-MM-DD>-background.md` 并交付前，必须逐条核对以下 6 项门禁：

1. **[门禁 1 — 9 节齐全]**：1–9 节标题完整且顺序一致，无缺漏章节。
2. **[门禁 2 — 分部加总对齐]**：第 2 节各业务分部收入之和 = 第 3 节对应期间总收入（若有总部/抵消项已显式单列）。
3. **[门禁 3 — 3 年 + 4 季完整]**：第 3 节包含完整 3 个已审计财年，第 4 节包含连续最近 4 个报告单季（非累计口径，若仅披露半年度如港股需显式注明 H1/H2）。
4. **[门禁 4 — 市值与 EV 恒等]**：第 5 节净现金/净负债与第 6 节市值、EV 口径一致（`EV ≈ 市值 + 总债务 - 现金及短期投资`）。
5. **[门禁 5 — 事实与观点隔离]**：第 1–6 节纯事实与财务数据，不含主观多空判断；看点与风险集中在第 8–9 节。
6. **[门禁 6 — 引用闭环]**：正文所有核心财务数字与市场数据均带 `[引用N]` 标记，且与文末 `## 引用` 一一对应。

---

## 5. 知识层与交付动作

1. 若当前工作空间尚未初始化 `data/company.json`（渲染进 `agent.md` 托管摘要块，`company` 不单独渲染 `company.md`），可用本次核实的事实字段调用 `knowledge_update(doc="company", ...)` 补齐公司基础档案（不捏造 thesis）。
2. 将完整稿件写入 `drafts/<YYYY-MM-DD>-background.md`。
3. 如用户要求正式发布，先调用 `check_draft` 完成数字核验（未核实与冲突均为 0），再调用 `publish_report`。
