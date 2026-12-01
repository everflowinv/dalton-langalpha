# 来源层级、身份、去重与合规（Evidence & Sources）

## 1. 基金 6 级来源层级与禁用来源

当不同来源对同一事实或数字存在冲突时，严格按以下 6 级权威度从高到低采信：

1. **Level 1 — 监管法定披露（`filing`，默认 tier 1）**：SEC 10-K/10-Q/8-K/20-F、港交所披露易公告、巨潮资讯法定财报。
2. **Level 2 — 公司官方材料与电话会转写（`company` / 知识层 `company_release`、`transcript`，默认 tier 2）**：业绩新闻稿（Earnings Release）、投资者演示文稿（IR Deck）、业绩电话会/发布会转写（Prepared Remarks & Confirmed Q&A<!-- DALTON_CAP:alphaengine -->，包括 AlphaEngine ASR 稿<!-- /DALTON_CAP -->；卖方回访转写记 tier 3）。
3. **Level 3 — 具名机构研报与一致预期（`broker_report` / `consensus`，默认 tier 3）**：具名卖方深度/点评研报<!-- DALTON_CAP:alphaengine|sales_notes -->（<!-- DALTON_CAP:alphaengine -->AlphaEngine<!-- /DALTON_CAP --><!-- DALTON_CAP:alphaengine,sales_notes -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes -->Sales Notes 原件<!-- /DALTON_CAP -->）<!-- /DALTON_CAP -->、卖方一致预期（`consensus`，直接记 `consensus` 而不必硬塞进 `broker_report`）。
4. **Level 4 — 官方/协会统计与第三方独立产业数据（`official_data`，默认 tier 4）**：央行/FRED/财政部/行业协会官方统计、上下游上市公司披露、供应链独立调研、行业监测数据库。
5. **Level 5 — 专家访谈与团队内部纪要（`expert` / `internal_note`，默认 tier 5）**：<!-- DALTON_CAP:guidepoint|alphaengine|company_wiki --><!-- DALTON_CAP:guidepoint -->Guidepoint 专家纪要<!-- /DALTON_CAP --><!-- DALTON_CAP:guidepoint,company_wiki -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:company_wiki -->公司 Wiki 中的专家访谈<!-- /DALTON_CAP --><!-- DALTON_CAP:alphaengine,guidepoint|alphaengine,company_wiki -->与 <!-- /DALTON_CAP --><!-- DALTON_CAP:alphaengine -->AlphaEngine 中的专家访谈<!-- /DALTON_CAP --><!-- DALTON_CAP_ELSE -->公开或用户提供的专家访谈与调研纪要<!-- /DALTON_CAP -->（必须标明专家身份、日期与验证状态，经营数字标"单一来源估计"），以及团队内部对话或纪要（`internal_note`，默认 tier 5，视引述内容可标 3–5）。
6. **Level 6 — 财经新闻与社媒讨论（`news` / `derived`，默认 tier 6）**：新闻报道<!-- DALTON_CAP:tmtb -->、TMTB<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->、FUNDA AI 摘要<!-- /DALTON_CAP --><!-- DALTON_CAP:!tmtb,!funda_ai -->与第三方资讯摘要<!-- /DALTON_CAP -->等**仅作研究线索**，涉及财务或经营数字时必须回溯到 Level 1–5 原始出处。
7. **本方模型推导（知识层 `model`，默认 tier 2–3）**：引用工作区财务模型（必须指向 `source.ref.kind="model_cell"` 的具体 `Sheet!Cell`，且**不能标 tier 1**）。

**绝对禁用来源**：**百度百科**（任何情况下不得作为事实、历史沿革或行业数据的来源）。

### 1.1 七类证据标签（Evidence Labels）与知识层 `figures.label` 对照

工作表与研究底稿中的每项承重数字和主张归入下表七类之一；模型五层分类见 `references/model-standards.md` §4。`needs-source`（待补来源）仅用于起草阶段，经 `publish_report` 正式发布前须清零（找到来源或按 §8 处置；不拦截草稿与当日研究笔记的缺口披露）。**注意**：下表七类标签与模型五层标签用于底稿与表格标注，写入知识层 `thesis.evidence[].figures[].label` 时须按末列转换为 schema 允许的六值枚举（严禁把 `fact` 等底稿标签直接填进 `figures.label`）。

| 底稿证据标签 | 适用对象 | 随附信息 | 给读者看的中文写法 | 对应知识层 `figures.label` |
|---|---|---|---|---|
| `fact` | 一手文件披露数，或数据工具返回的已结账期数据 | 文件名与归档编号，或工具调用出处 | 已披露 / 报告数 | 直接披露填 `reported`；纯算术衍生值填 `estimate`（保留计算式与一手来源） |
| `company claim` | 公司单方面口径，无独立第三方印证（指引、自报份额、市场空间） | 发言场合与日期 | 管理层口径 / 公司自定口径 | `company_guidance` |
| `street estimate` | 卖方一致预期或单个分析师预测 | 取数时间，以及分析师人数或机构名称 | 卖方一致预期（N 位分析师，截至日期）或具名机构估计 | 多位分析师一致预期填 `consensus`；单一机构/分析师预测填 `estimate`（注明机构与日期） |
| `model-derived` | 由已标注输入计算或求解出的结果 | 输入项与计算口径；求解值另附目标值与重算条件 | 本方测算 / 模型推导 | `estimate` |
| `judgement` | 分析师观点而非测量值 | 一句话依据 | 本方判断 | `research_judgement` |
| `assumption` | 为推进测算而选定的无直接证据输入 | 设定依据及对结果的影响方向 | 假设 | `assumption` |
| `needs-source` | 稿件需要但尚未取到来源的数字（仅起草期使用） | 已检索范围与所需补充来源 | 正式发布前清零，不印在终稿 | 不入库（补齐后再写） |

### 1.2 数据新鲜度与时点标注（Freshness）

每个数字区分 **as-of（数据所属时点）** 与 **取数时间**，两者不同时分开记录（例如今日拉取的季度持仓，所属时点为季末）。价格、市值、企业价值、各类价格倍数、指数点位、汇率、收益率/利差、空头与借券数据、期权快照与隐含波动、一致预期、持股比例，以及含"目前""当前""现在"的句子，每次出现均须带所属时点。

| 数据类型 | 有效期限 | 触发刷新条件 |
|---|---|---|
| 盘中价、指数、汇率 | 仅陈述“当前/实时”水平时 1 分钟内（已标明收盘日的价格按下方收盘价行执行） | 每次陈述实时当前水平前 |
| 收盘价、市值及各类价格倍数 | 拉取当日 | 下一交易日开盘 |
| 卖方一致预期 | 7 天 | 财报发布、业绩预告或指引调整（区分用途：财报前冻结快照继续保留用于事件对账与 beat/miss 比较；财报后最新一致预期用于当前预期与远期估值） |
| 历史财务报告数 | 至下一次定期报告 | 后续申报文件或财务重述 |
| 公司指引 | 至下一次指引事件 | 修订指引的公告或电话会 |
| 持股与机构持仓 | 对应报告季度 | 下一披露窗口 |
| 空头与借券数据 | 至下一次官方公布 | 下一结算日 |
| 期权快照与隐含波动 | 当日交易时段 | 下一交易日 |
| 宏观序列 | 至下一次官方发布 | 新发布或前值修正 |
| 行业规模与份额研究 | 12 个月（须标发布年份） | 更新研究或行业结构变化 |
| 电话会纪要与新闻线索 | 作为“最新经营事实”引用的电话会纪要不超过 1 个季度（历史财报反应与管理层指引兑现记录豁免）；新闻当日有效 | 新一季电话会或后续新进展 |
<!-- DALTON_CAP:batch4_connectors -->
---

## 2. 来源身份与连接器 `_sources.identity` 对照表<!-- DALTON_CAP:company_wiki|sales_notes|tmtb|funda_ai|alphaengine|guidepoint -->

各来源提供的证据与连接器工具选用规则，统一以 `<mcp-servers>`、`<data_map>` 及 `.agents/tools/docs/<server>/` 的工具说明为准，此处不再重复抄录。<!-- /DALTON_CAP -->

下表列明各数据源连接器实际返回的 `_sources.identity` 字段值，以及写作与知识层入库时结合原文判断来源类型的方法：

| 路由与操作（route / operation） | `document_id` 格式 | 实际返回的 `_sources.identity` 与原文归类 | `publisher`（发布方） | `as_of` 口径 |
|---|---|---|---|---|<!-- DALTON_CAP:alphaengine -->
| `dalton_alphaengine` (`search_library` / `get_document`；仅此两操作生成研究文档 `_sources`，`list_recording_tasks` / `get_recording_status` / `get_recording_task` / `get_document_info` / `list_attachments` / `list_filters` / `auth_status` 不生成研究文档来源) | `alphaengine:{doc_id}`（完整不透明字符串 ID，保留 `_inst_` 后缀） | 结合 `document_code` / `type_id` / `type_name` / `type_show_name` 映射：业绩说明会（`IND_SECOND_5FA442AE` / `SimultaneousInterpretation` / 业绩会）与公司公告（`companyAllAnnouncement`）→ `company`；专家库（`expert_summary` / 专家）→ `expert`；资讯（`news`）→ `news`；卖方研报与点评（`comment` / `chinaReport` / `foreignReport`，或细分类型明确为券商/卖方研报）→ `broker_report`；**`document_code="summary"` 且细分类型未确认为卖方的个人/机构会议、三方报告（`thirdReport`）、全球智库（`globalThinkTank`）及未知类型均保持 `unknown`（录制范围或资料大类本身不足以证明卖方身份，不默认判卖方）** | `sources[0]` 机构名 | `publish_time`（缺发布时间时留空、`as_of_basis="unknown"`，不用调用日期冒充；`rank_date` 是入库排序时间，非会议开始时间） |<!-- /DALTON_CAP --><!-- DALTON_CAP:guidepoint -->
| `dalton_guidepoint` (`search_library`) | 直接使用 `_sources` 返回的 `document_id`（`guidepoint:<访谈ID>`）原值 | `expert` | `"Guidepoint · {title}, {company}"`（**不写姓名**） | `date` (`call_date`) |<!-- /DALTON_CAP --><!-- DALTON_CAP:alphaengine -->
| `dalton_alphaengine` (`transcript`) | `alphaengine:{doc_id}` | 公司电话会 → `_sources` 标 `company`，知识层 `source.type` 记 `transcript`（tier 2，含 AlphaEngine ASR 稿）；卖方回访 → `broker_report` / `transcript`（tier 3） | `sources` | `publish_time` |<!-- DALTON_CAP_ELSE -->
| 财报电话会纪要（`transcript`） | 公开纪要 URL 或归档 ID | 公司电话会 → `_sources` 标 `company`，知识层 `source.type` 记 `transcript`（tier 2）；卖方回访 → `broker_report` / `transcript`（tier 3） | 纪要发布方或公司 IR | 发布日期 |<!-- /DALTON_CAP --><!-- DALTON_CAP:company_wiki -->
| `dalton_company_wiki` (`search` / `read` / `list` / `topic`) | `wiki:<id>` | 接口返回 `internal_note`；引用与入库按原文内容判断来源类型：专家访谈 → `expert`，管理层纪要 → `company`（知识层可记 `transcript`），券商研报/卖方交流/业绩点评 → `broker_report`，微信文章 → `news`，团队内部笔记 → `internal_note`（默认 tier 5） | `original_source`（缺省为 `"company-wiki"`） | `date` (`document_date`) |<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes -->
| `dalton_sales_notes` (`search` / `read` / `list`) | `mail:<id>` / `digest:<id>` | 接口返回 `internal_note`；引用与入库按原文判断来源类型：单封卖方/销售台邮件 → `broker_report`（盘面点评按 Track B 处理），汇总层 `layer=digest` 只作线索（非独立来源）：回溯到原始邮件后，按原件的来源类型引用和入库 | 发件方 `original_source`（缺省为 `"sales-notes"`） | `date` (`document_date`) |<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->
| `dalton_tmtb` (`search` / `read` / `list`) | `tmtb:<id>` | 接口返回 `internal_note`；引用与入库按原文判断为 `news`（第三方行业通讯，涉及财务或经营数字须回溯原始出处） | `original_source`（缺省为 `"tmtb"`） | `date` |<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->
| `dalton_funda_ai` (`search` / `read` / `list`) | `funda:<id>` | 接口返回 `internal_note`；第三方汇总摘要只作线索（非独立来源）：关键数字回溯到原件后，按原件的来源类型引用和入库 | `original_source`（缺省为 `"funda-ai"`） | `date`（或原文 `published_at`） |<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes|tmtb|funda_ai|guidepoint|alphaengine -->
| `dalton_research_all` (`search` / `read` / `list` / `get_document` 跨库检索已启用的研究源) | 保留各源 `document_id`，合并 `alternate_document_ids` | 保留所属原始连接器返回的 `_sources.identity`，再按上面对应源的规则结合原文判断来源类型 | 各源发布方 | 各源日期 |<!-- /DALTON_CAP -->
| `dalton_sec` (`list_filings` / `get_company_facts` / `search_filing_text` / `read_filing_item`) | `sec:{accession}` | `filing` | `"SEC EDGAR"` | `filing_date` (`filed`) |<!-- DALTON_CAP:estimates -->
| `dalton_estimates` (`consensus`) | `estimates:yahoo:{ticker}:{fetched_at}` | `_sources` 标 `street_estimate`；知识层 `source.type` 记 `consensus`（tier 3） | `"Yahoo Finance via yfinance"` | `fetched_at` |<!-- /DALTON_CAP -->
| `dalton_macro` (`fred` / `treasury`) | `fred:{series}` / `treasury:{dataset}` | `official_data` | `"FRED"` / `"US Treasury"` | `observation_date` |<!-- DALTON_CAP:data_jobs -->
| `dalton_market_regime` (`snapshot` / `us_topbottom` / `crowding` / `cn_leverage`) | `regime:<op>:<date>` | `derived`（Dalton 市场监控数据任务产物） | `"OpenClaw"`（兼容保留的来源字段值） | 数据日期（`date` / `trade_date` / `as_of`） |<!-- /DALTON_CAP --><!-- DALTON_CAP:cn_hk -->
| `dalton_cnhk` (`filings`) | `cn-hk:{ticker}:{date}:{index}` | `filing` | `"cninfo"`（巨潮资讯；港股未覆盖时补 HKEXnews 原文链接） | 公告日期 (`date`) |
| `dalton_cnhk` (`ask`) | 无独立归档 ID（平台聚合表） | 二手初值线索（非 `filing`，核心财务数须回公告核实） | 底层平台（AkShare / 东财 / 同花顺 / 新浪等，见 `plan.source`） | 报告期 / 查询日（无历史 as-of 保证） |<!-- /DALTON_CAP -->
<!-- DALTON_CAP_ELSE -->
---

## 2. 来源身份与 <!-- DALTON_CAP:researchdata_bridge -->`researchdata` 的 <!-- /DALTON_CAP -->`_sources.identity` 对照表<!-- DALTON_CAP:researchdata_bridge -->

各来源提供的证据与 `research` 路由选用规则，统一以 `<mcp-servers>` 中 `researchdata` 的说明与 `.agents/tools/docs/researchdata/research.md`（由 `scripts/dalton/researchdata_bridge.py` 的 `RESEARCH_EVIDENCE_AND_ROUTE_GUIDE` 单一来源生成）为准，此处不再重复抄录。<!-- /DALTON_CAP -->

下表列明各数据源连接器实际返回的 `_sources.identity` 字段值，以及写作与知识层入库时结合原文判断来源类型的方法：

| 路由与操作（route / operation） | `document_id` 格式 | 实际返回的 `_sources.identity` 与原文归类 | `publisher`（发布方） | `as_of` 口径 |
|---|---|---|---|---|<!-- DALTON_CAP:alphaengine -->
| `alphaengine` (`search_library` / `get_document`；仅此两操作生成研究文档 `_sources`，`list_recording_tasks` / `get_recording_status` / `get_recording_task` / `get_document_info` / `list_attachments` / `list_filters` / `auth_status` 不生成研究文档来源) | `alphaengine:{doc_id}`（完整不透明字符串 ID，保留 `_inst_` 后缀） | 结合 `document_code` / `type_id` / `type_name` / `type_show_name` 映射：业绩说明会（`IND_SECOND_5FA442AE` / `SimultaneousInterpretation` / 业绩会）与公司公告（`companyAllAnnouncement`）→ `company`；专家库（`expert_summary` / 专家）→ `expert`；资讯（`news`）→ `news`；卖方研报与点评（`comment` / `chinaReport` / `foreignReport`，或细分类型明确为券商/卖方研报）→ `broker_report`；**`document_code="summary"` 且细分类型未确认为卖方的个人/机构会议、三方报告（`thirdReport`）、全球智库（`globalThinkTank`）及未知类型均保持 `unknown`（录制范围或资料大类本身不足以证明卖方身份，不默认判卖方）** | `sources[0]` 机构名 | `publish_time`（缺发布时间时留空、`as_of_basis="unknown"`，不用调用日期冒充；`rank_date` 是入库排序时间，非会议开始时间） |<!-- /DALTON_CAP --><!-- DALTON_CAP:guidepoint -->
| `dalton_guidepoint` (`search_library`) | 直接使用 `_sources` 返回的 `document_id`（`guidepoint:<访谈ID>`）原值 | `expert` | `"Guidepoint · {title}, {company}"`（**不写姓名**） | `date` (`call_date`) |<!-- /DALTON_CAP --><!-- DALTON_CAP:alphaengine -->
| `transcript` (`transcript`) | `alphaengine:{doc_id}` | 公司电话会 → `_sources` 标 `company`，知识层 `source.type` 记 `transcript`（tier 2，含 AlphaEngine ASR 稿）；卖方回访 → `broker_report` / `transcript`（tier 3） | `sources` | `publish_time` |<!-- DALTON_CAP_ELSE -->
| 财报电话会纪要（`transcript`） | 公开纪要 URL 或归档 ID | 公司电话会 → `_sources` 标 `company`，知识层 `source.type` 记 `transcript`（tier 2）；卖方回访 → `broker_report` / `transcript`（tier 3） | 纪要发布方或公司 IR | 发布日期 |<!-- /DALTON_CAP --><!-- DALTON_CAP:company_wiki -->
| `dalton_company_wiki` (`search` / `read` / `list` / `topic`) | `wiki:<id>` | 接口返回 `internal_note`；引用与入库按原文内容判断来源类型：专家访谈 → `expert`，管理层纪要 → `company`（知识层可记 `transcript`），券商研报/卖方交流/业绩点评 → `broker_report`，微信文章 → `news`，团队内部笔记 → `internal_note`（默认 tier 5） | `original_source`（缺省为 `"company-wiki"`） | `date` (`document_date`) |<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes -->
| `dalton_sales_notes` (`search` / `read` / `list`) | `mail:<id>` / `digest:<id>` | 接口返回 `internal_note`；引用与入库按原文判断来源类型：单封卖方/销售台邮件 → `broker_report`（盘面点评按 Track B 处理），汇总层 `layer=digest` 只作线索（非独立来源）：回溯到原始邮件后，按原件的来源类型引用和入库 | 发件方 `original_source`（缺省为 `"sales-notes"`） | `date` (`document_date`) |<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->
| `dalton_tmtb` (`search` / `read` / `list`) | `tmtb:<id>` | 接口返回 `internal_note`；引用与入库按原文判断为 `news`（第三方行业通讯，涉及财务或经营数字须回溯原始出处） | `original_source`（缺省为 `"tmtb"`） | `date` |<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->
| `dalton_funda_ai` (`search` / `read` / `list`) | `funda:<id>` | 接口返回 `internal_note`；第三方汇总摘要只作线索（非独立来源）：关键数字回溯到原件后，按原件的来源类型引用和入库 | `original_source`（缺省为 `"funda-ai"`） | `date`（或原文 `published_at`） |<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes|tmtb|funda_ai|guidepoint|alphaengine -->
| `dalton_research_all` (`search` / `read` / `list` / `get_document` 跨库检索已启用的研究源) | 保留各源 `document_id`，合并 `alternate_document_ids` | 保留所属原始连接器返回的 `_sources.identity`，再按上面对应源的规则结合原文判断来源类型 | 各源发布方 | 各源日期 |<!-- /DALTON_CAP -->
| `sec` (<!-- DALTON_CAP:researchdata_bridge -->`researchdata` 或 <!-- /DALTON_CAP -->`dalton_sec`) | `sec:{accession}` | `filing` | `"SEC EDGAR"` | `filing_date` (`filed`) |
| `estimates` (`consensus`) | `estimates:yahoo:{ticker}:{fetched_at}` | `_sources` 标 `street_estimate`；知识层 `source.type` 记 `consensus`（tier 3） | `"Yahoo Finance via yfinance"` | `fetched_at` |
| `fred` / `treasury` | `fred:{series}` / `treasury:{dataset}` | `official_data` | `"FRED"` / `"US Treasury"` | `observation_date` |<!-- DALTON_CAP:researchdata_bridge -->
| `market-regime` (`snapshot` / `us_topbottom` / `crowding` / `cn_leverage`) | `regime:<op>:<date>` | `derived`（Dalton 市场监控数据任务产物） | `"OpenClaw"`（兼容保留的来源字段值） | 数据日期（`date` / `trade_date` / `as_of`） |
| `cn-hk` (`filings`) | `cn-hk:{ticker}:{date}:{index}` | `filing` | `"cninfo"`（巨潮资讯；港股未覆盖时补 HKEXnews 原文链接） | 公告日期 (`date`) |
| `cn-hk` (`ask`) | 无独立归档 ID（平台聚合表） | 二手初值线索（非 `filing`，核心财务数须回公告核实） | 底层平台（AkShare / 东财 / 同花顺 / 新浪等，见 `plan.source`） | 报告期 / 查询日（无历史 as-of 保证） |<!-- /DALTON_CAP -->
<!-- /DALTON_CAP -->
---

## 3. 来源链去重（Source Chain Deduplication）

- **同源转述只算一条**：同一份大行研报或管理层表态被<!-- DALTON_CAP:sales_notes|tmtb|funda_ai -->邮件（`dalton_sales_notes`）、汇总（`digest`）、`TMTB`、`FUNDA AI` 或<!-- DALTON_CAP_ELSE -->多家媒体、资讯摘要或<!-- /DALTON_CAP -->社媒多次转述时，在证据计数与支撑力度上**只算 1 条来源**，并优先引用最早或最完整的原始报告。
- **来源身份正面写，不追加否定**：来源用“机构 + 转述 / 估计”正面标明（如“据高盛路演转述”“某卖方估计”“某客户专家称”）；已经标明来源身份后，不再追加“这不是公司一手表态 / 不是管理层原话 / 不是公司披露”。
- **单源标注**：当某个行业数字、供应链传闻或竞争判断只有 1 家独立来源（尤其是单一券商或单一专家）时，正文必须显式标注**"单源观点"**或**"单一来源估计"**。
- **热度不等于共识**：转发量、点赞数或多封汇总邮件重复提及同一传闻，绝不构成"市场共识"或"多源交叉验证"。
- **来源冲突登记表（Conflict Register）**：两个来源对重要数字存在分歧时，先核对口径与期间一致，再按 §1 权威度裁决并在工作底稿或文末附注登记：`主张｜来源 A 与数值｜来源 B 与数值｜选用｜理由｜什么能定论`。直接写明选用结果与理由，不取两者平均数；同一权威层级且暂无定论时，两个值都保留，若该主张承重则按 `SKILL.md` §2 将就绪等级降至 `not-ready`。

---

## 4. 关键数字的双源交叉验证与两条证据轨道（Track A / Track B）

- 支撑核心 Thesis 支柱、驱动树核心假设或估值结论的**关键非财报数字**（如市场份额、单客获客成本、特定产品毛利率、未披露的某业务流水），至少需要 **2 个独立来源**交叉验证。
- 若暂时只有 1 个独立来源，必须标明"单源待验证"，并在 `agenda.md` 中列入下一项核实计划。

### Track B：市场预期观察（用来回答"市场在想什么"）

证据分两条轨道，各自适用不同规则：

- **Track A（经营事实）**：支撑 Thesis 支柱、驱动树假设与估值结论的公司经营事实与数字，适用 §1 的 6 级层级与上面的双源规则。
- **Track B（市场预期观察）**：<!-- DALTON_CAP:tmtb -->TMTB（科技媒体通信行业简报）、<!-- /DALTON_CAP -->sales color（卖方销售台的盘面点评）、买方 bogey（买方预期门槛）、买方持仓描述等材料，在用来说明**"市场在想什么、在交易什么"**时，只需标注**是谁的观点（身份 / 机构）、什么时点、来源链与置信度（高 / 中 / 低）**即可使用，**不适用双源规则**；同一来源链去重后，多次转述只算一条。
- **不得跨轨**：同一条市场观察**不得**用来支撑公司的经营事实或支柱数字（份额、增速、利润率等）；经营事实回到 Track A 的层级与双源规则。
- **买方 bogey 拿不到时**：写明原因即可（未检索到 / 渠道未覆盖），**不得因此压低 `conviction`（确信度）**；买方预期为空是合法状态（见 §5 第 4 类身份的定义）。
- **结构化标注方式**：在 `thesis.evidence` 中可将市场预期观察标为 `source.type="market_color"`（默认 tier 5，不可单独支撑核心支柱的经营事实），同时在 `thesis.market_view`（`summary`、`observations`、`positioning`、`figures`）中按结构化字段记录市场观点、预期观察（每条 `observations` 含主张 `claim`、来源身份 `who`、日期 `as_of`、来源引用 `sources` 与置信度 `confidence`；数字指标写入 `market_view.figures`，含 `metric`、`period`、`value`、`unit`、`label`）与持仓拥挤度判断（完整字段路径与样例见 `.agents/skills/dalton-knowledge/references/structured-write-example.md`）。

---

## 5. 买方门槛与五类预期身份的严格区分

正文中引用任何预期、目标或门槛数字时，必须明确区分以下五类身份，**严禁混用或把分歧数字简单算术平均成所谓"市场共识"**：

1. **公司指引（Company Guidance / Company Claim）**：管理层在财报或电话会给出的正式区间（注明日与口径，如 GAAP vs Non-GAAP）。
2. **卖方一致预期（Street Consensus，`_sources` 标 `street_estimate`，知识层 `source.type` 记 `consensus`，默认 tier 3）**：如 Yahoo Finance / Visible Alpha / Bloomberg 汇总的均值与中位数（须写明取数时间 `fetched_at` 与样本分析师人数；写入知识档案时直接用 `source.type="consensus"`，不要硬塞成 `broker_report`）。
3. **具体机构预测（Named Broker Estimate，`broker_report`）**：如"Morgan Stanley（2026-10-12）预计 FY26 收入为……"。不同卖方存在明显分歧时，直接呈现分歧区间（如"多头卖方看 X，空头卖方看 Y"），**不得自行取平均数冒充共识**。
4. **明确的买方门槛（Explicit Buy-Side Bar / Bogey）**：仅当研报或销售笔记（Sales Notes）明确写出买方预期（如"买方 bogey 在 +18% YoY"）时才可标为买方门槛，并注明来源机构与日期。
5. **作者判断 / 模型推导（House View / `judgement` / `model-derived`）**：我们自己的预测或由 `implied_model` 倒推的数字，必须与外部预期严格分开。

---

## 6. 电话会提问口径（Analyst Question Caveat）

- 在阅读业绩电话会纪要（Transcript）或调研纪要时，如果某个数字是由**提问分析师在问题中说出**（例如："如果假设你们 Q4 AI 收入达到 50 亿美元……"），而管理层在回答中**没有明确确认**该数字，引用时必须标注：**"分析师提问口径，管理层未确认"**，严禁将其当作公司披露或管理层认可的事实。

---

## 7. "本轮未取得" vs "公司未披露" vs "`ok: false` 取数失败"
<!-- DALTON_CAP:batch4_connectors -->
- **严禁把检索未命中直接写成"公司未披露"**：当工具未搜到某项数据时，只能表述为**"本轮未取得"**。
<!-- DALTON_CAP:alphaengine|estimates|cn_hk|community_sources|data_jobs|researchdata_bridge -->- **`ok: false` 不等于"没有数据"**：
  - 数据连接器返回 `ok: false` 时，`error` 会写明具体错误类别（`参数错误`、`上游不可用`、`权限或额度`、`没有匹配`），并附带 `hint` 指明下一步操作（换参数、换工具、换数据源，或如实报告失败）。
  - 智能体必须先按 `hint` 处理（例如查阅 `.agents/tools/docs/<server>/` 核对参数说明，或根据 `normalized_params` 核对参数后重试，或切换备用数据源）；如果按 `hint` 处理后仍无法取数，**按 `writing.md` §2 第 5 条如实披露取数失败及原因（均不贴工具报错原文）**，**严禁把 `ok: false` 当成"没有数据"继续往下写，也严禁写成"没有新信息 / 没有相关信息 / 无新增"**。
  - **真正的"没有匹配"与出错分开**：查询执行成功但没有命中记录时，接口返回 `ok: true` 加空结果，并带上 `empty_reason`（如 `no_matching_records`、`no_matching_transcripts`）；此时可根据 `hint` 换公司名（`dalton_alphaengine.transcript` 仅来自 AlphaEngine，中英文公司名用 `|` 分隔）或扩大时间范围 `start`/`end` 重试。<!-- DALTON_CAP_ELSE -->- **工具取数失败不等于"没有数据"**：
  - 数据工具返回错误或超时时，先核对参数或改用备用公开数据源重试；如果仍无法取数，**按 `writing.md` §2 第 5 条如实披露取数失败及原因（均不贴工具报错原文）**，**严禁把调用失败当成"没有数据"继续往下写，也严禁写成"没有新信息 / 没有相关信息 / 无新增"**。
  - **真正的"没有匹配"与出错分开**：查询执行成功但没有命中记录时，可尝试更换公司中英文名称或扩大时间范围重试。<!-- /DALTON_CAP -->
<!-- DALTON_CAP_ELSE -->
- **严禁把检索未命中直接写成"公司未披露"**：当工具未搜到某项数据时，只能表述为**"本轮未取得"**。
<!-- DALTON_CAP:researchdata_bridge -->- **`ok: false` 不等于"没有数据"**：
  - `researchdata` 返回 `ok: false` 时，`error` 会写明具体错误类别（`参数错误`、`上游不可用`、`权限或额度`、`没有匹配`），并附带 `hint` 指明下一步操作（换参数、换 `operation`、换数据源，或如实报告失败）。
  - 智能体必须先按 `hint` 处理（例如不确定参数时查 `catalog(route=...)`，或根据 `normalized_params` 核对参数后重试，或切换备用数据源）；如果按 `hint` 处理后仍无法取数，**按 `writing.md` §2 第 5 条如实披露取数失败及原因（均不贴工具报错原文）**，**严禁把 `ok: false` 当成"没有数据"继续往下写，也严禁写成"没有新信息 / 没有相关信息 / 无新增"**。
  - **真正的"没有匹配"与出错分开**：查询执行成功但没有命中记录时，接口返回 `ok: true` 加空结果，并带上 `empty_reason`（如 `no_matching_records`、`no_matching_transcripts`）；此时可根据 `hint` 换公司名（`transcript` 仅来自 AlphaEngine，中英文公司名用 `|` 分隔）或扩大时间范围 `start`/`end` 重试。<!-- DALTON_CAP_ELSE -->- **工具取数失败不等于"没有数据"**：
  - 数据工具返回错误或超时时，先核对参数或改用备用公开数据源重试；如果仍无法取数，**按 `writing.md` §2 第 5 条如实披露取数失败及原因（均不贴工具报错原文）**，**严禁把调用失败当成"没有数据"继续往下写，也严禁写成"没有新信息 / 没有相关信息 / 无新增"**。
  - **真正的"没有匹配"与出错分开**：查询执行成功但没有命中记录时，可尝试更换公司中英文名称或扩大时间范围重试。<!-- /DALTON_CAP -->
<!-- /DALTON_CAP -->- **三种状态不得互相改写**：检索未命中是“本轮未取得”，公司文件里没有该项是“未披露”，`ok: false` 是调用失败。缺口放在哪里、同一缺口全文只说明一次，见 `writing.md` §2 第 5 条。

---

## 8. 推导与事实的边界（Inference vs. Fact）

推算结果标明是推算并写出关键假设；能由输入确定的计算直接陈述；涉及未识别的行为或因果时，用一次与证据强度匹配的限定（如"可能"或"与…一致"），不给同一判断叠加多个弱化词（如同时叠用"可能""初步""尚待确认""假说"），也不得写成公司行为或客户构成的既成事实。

1. **推算注明假设**：由其他数字倒推的结果必须标明是推算，写出关键假设和它不能识别的部分。未披露不等于不存在。
2. **组合统计不识别单个组成项**：组合均值、合计或加权结果不能用来判定或排除其中某一个组成项。
3. **检索结论限定时间与范围**：没有命中只说明已查的时间、文件类型和范围内没有命中，不能写成“从不”或范围之外的结论。与 §7 的“本轮未取得”同一纪律。
4. **无支撑承重主张的处置**：删掉它会改变结论的主张属于"承重主张"。认真检索后仍无来源支撑时，只有两种处理方式：默认删掉该主张及所有依赖它的结论；或改标为 `assumption`（假设）、写明什么能证实它，并按 `SKILL.md` §2 重新判定就绪等级以披露证据边界（依赖无支撑假设的结论标 `not-ready`，有意精简的初筛稿标 `screen-grade`；不改变原有工作流交付与 `publish_report` 审批规则）。仅把措辞改软不算解决问题。
5. **精度与单源/多源措辞纪律**：由假设推出的数字最多保留两位有效数字，只知道区间时直接给区间，不写虚假精度；两项及以上独立高等级来源一致时直接陈述并标引用，单一高等级来源须在句中点名具体来源（不写成“已确认”或“多方印证”）；其余各类证据的读者写法统一按 §1.1 执行，不把外部预期、模型推导或本方判断写成无主语的既成事实。

---

## 9. 数字底表原则（Primary Table Rule）

<!-- DALTON_CAP:batch4_connectors -->- **目标公司的历史财务数字只取一手法定底表**（美股 SEC 10-K/10-Q/20-F、港股 HKEX 披露易业绩公告与年报/中报、A 股巨潮资讯法定定期报告与公告附注）：研报、新闻、摘要<!-- DALTON_CAP:cn_hk -->或 `dalton_cnhk.ask` 平台财务表<!-- /DALTON_CAP -->里引用的目标公司历史财务数据只能作初筛线索与初值，入表与成稿前美股必须用 `dalton_sec` 核对底表，港股与 A 股必须<!-- DALTON_CAP:cn_hk -->用 `dalton_cnhk.filings(ticker=..., start=..., end=..., limit=...)` 调取官方公告原文/PDF（查不到，或者需要仅英文版的公告时，再用 `web_search` 查 `site:hkexnews.hk`）<!-- DALTON_CAP_ELSE -->通过 `web_search` 查披露易（`site:hkexnews.hk`）、巨潮资讯或交易所官网调取官方公告原文/PDF <!-- /DALTON_CAP -->核实。
<!-- DALTON_CAP_ELSE -->- **目标公司的历史财务数字只取一手法定底表**（美股 SEC 10-K/10-Q/20-F、港股 HKEX 披露易业绩公告与年报/中报、A 股巨潮资讯法定定期报告与公告附注）：研报、新闻、摘要<!-- DALTON_CAP:researchdata_bridge -->或 `researchdata.finance(route="cn-hk", operation="ask")` 平台财务表<!-- /DALTON_CAP -->里引用的目标公司历史财务数据只能作初筛线索与初值，入表与成稿前美股必须用 `dalton_sec`<!-- DALTON_CAP:researchdata_bridge --> 或 `researchdata.finance(route="sec")`<!-- /DALTON_CAP --> 核对底表，港股与 A 股必须<!-- DALTON_CAP:researchdata_bridge -->用 `researchdata.finance(route="cn-hk", operation="filings", ticker=..., start=..., end=..., limit=...)` 调取官方公告原文/PDF（查不到，或者需要仅英文版的公告时，再用 `web_search` 查 `site:hkexnews.hk`）<!-- DALTON_CAP_ELSE -->通过 `web_search` 查披露易（`site:hkexnews.hk`）、巨潮资讯或交易所官网调取官方公告原文/PDF <!-- /DALTON_CAP -->核实。
<!-- /DALTON_CAP -->- **拿不到就写"本轮未取得"**：如果某个细分指标底表未披露，直接写"未披露 / 本轮未取得"，**严禁用口径相近但不同的数字顶替**（例如不得用总 GMV 顶替自营 GMV，不得用含税收入顶替不含税收入）。
<!-- DALTON_CAP:batch4_connectors -->
---

## 10. 合规口径（全文照录）

<!-- DALTON_CAP:guidepoint|alphaengine -->> 专家访谈、管理层交流（包括转入基金 wiki 的材料）以及 Guidepoint 的检索结果，都已经过用户的合规流程，可以使用（2026-10-15 确认，2026-10-18 owner 再次确认范围包括 Guidepoint）。这包括以公司在职员工口吻发言的专家，以及高管小范围交流。照常使用，不要自行以"重大非公开信息"为由排除。
>
> 引用时写日期和专家身份（写身份，不写姓名），并注明可靠性（已证实、被反驳、互相矛盾）。专家给出的经营数字，标为"单一来源估计"，与公司披露和卖方数据分开写。
>
> Guidepoint 原文引用不超过 20 个词，并附 `source_attribution`；不得用于 KYC 或合规筛查。

适用范围已定：wiki 里的专家访谈和管理层交流、AlphaEngine 里的专家和调研纪要、Guidepoint 检索结果，一律可用并标专家身份。<!-- DALTON_CAP_ELSE -->> 公开渠道或用户提供的专家访谈、行业会议纪要与管理层交流材料，引用时须写明日期和受访者身份（写身份，不写姓名），并注明可靠性（已证实、被反驳、互相矛盾）。专家给出的经营数字，标为"单一来源估计"，与公司披露和卖方数据分开写。<!-- /DALTON_CAP -->

---

## 11. 原文引用上限（Verbatim Quote Limits）

<!-- DALTON_CAP:guidepoint -->- **Guidepoint 专家材料**：单次直接原文引用**不超过 20 个英文词**（或等长中文），且必须附带 `source_attribution`（专家职位/公司身份 + 访谈日期，不写姓名）。
<!-- /DALTON_CAP -->- **<!-- DALTON_CAP:guidepoint -->其他<!-- /DALTON_CAP -->受版权保护的研报与纪要**：直接原文引用**不超过连续 3 句话**；超出部分必须使用分析性转述并标注来源身份与日期。

---

<!-- DALTON_CAP:cn_hk -->## 12. 港股与 A 股（`dalton_cnhk`）数据口径与核验纪律

针对港股（HKEX）与 A 股（上交所/深交所/北交所）标的，调用 `dalton_cnhk`（`ask` / `filings` / `quote`）时必须严格执行以下四条口径规则：

1. **平台财务表属二手初值，核心数字必须回法定公告核实**：
   - `dalton_cnhk.ask(query=..., limit=...)` 返回的利润表、资产负债表、现金流量表、财务指标、估值与分红回购汇总（底层源自 AkShare、东方财富、同花顺、新浪、腾讯等公开聚合接口）均属于**二手数据，仅可作为初筛与初值线索**。
   - 凡进入数字底表（`facts.md`）、财务镜头、财报点评或正式报告的**核心财务数字**（营业收入、毛利、营业利润、归母净利润、Non-IFRS/经调整利润、现金及定期存款、受限资金、理财/FVPL、有息负债、总股本、分红与实际回购金额），必须调用 `dalton_cnhk.filings(ticker=..., start=..., end=..., limit=...)` 获取巨潮资讯（cninfo）法定公告 PDF（`pdf_link`）或原文核实。
   - **港股披露易（HKEXnews）退路**：查不到，或者需要仅英文版的公告时，再用 `web_search` 查 `site:hkexnews.hk`。
2. **连接器参数与代码格式约束**：
   - `dalton_cnhk` 提供 `ask`、`filings` 与 `quote` 三个工具，常用参数为 `ticker`、`query`、`start`（`YYYY-MM-DD`）、`end`（`YYYY-MM-DD`）、`limit`（`1..100`）。
   - `dalton_cnhk.filings` 必传 `ticker`、`start`、`end`：`filings` 的 `end` 不得晚于当天（`TODAY`），否则整次调用失败（返回 `ok: false`）；当检索窗口终点做跨日外推（如 `end_plus_1d`）时，必须取 `end=min(end_plus_1d, TODAY)`。`ticker` 必须传**纯数字代码**——港股传 **5 位零填充数字**（如 `"00700"`、`"03690"`、`"09988"`），A 股传 **6 位纯数字**（如 `"600519"`、`"300750"`、`"000858"`），**不得带 `.HK` / `.SS` / `.SZ` 后缀**。
   - `dalton_cnhk.ask` 必传自然语言 `query`，每次调用只查**单一意图**（不要在同一条 query 中拼接多个意图）：在 `query` 中写明 5 位港股代码、6 位 A 股代码或中文简称及单一意图；其中资金流类查询必须带具体日期（如 `"宁德时代 300750 2026-10-21 主力资金净流入和成交额"`），两融、龙虎榜、十大股东、分红、回购、三表与 AH 溢价等各自单独调用一条 `ask`（如 `"00700 港股利润表"`、`"00700 港股资产负债表"`、`"600519 2026-10-21 两融"`、`"600519 2026-10-21 龙虎榜"`、`"600519 十大股东"`、`"00700 分红"`、`"00700 回购"`、`"AH溢价"`）。
3. **复权、分红、拆股、资金流回退口径与币种核对**：
   - **`ask` 返回的 `summary` 与回退口径核查**：必须读取 `ask` 返回的 `summary` 和实际来源（`plan.source`）；例如东财资金流接口失败时会自动退到同花顺**当日即时**口径并在 `summary` 里注明，成稿必须标注实际口径，若拿不到指定历史日的数据就如实写明缺口，不得把即时/最新值当作窗口内历史日终数。
   - **回报与复权口径**：核对区间涨跌幅与历史股东回报时，必须核实前/后复权状态（`dalton_cnhk` 底层 A 股日线默认前复权 `qfq`，港股日线默认不复权；当触发腾讯/新浪/东财跨源回退时，必须检查返回中的 `plan.source` 并在底稿注明复权口径），同时核查区间内的现金分红、送转股、拆股/合股除权。
   - **交易币种与报表币种严格分离**：港股大量公司以港币交易（`listing_currency="HKD"`）、以人民币或美元编制财报（`financial_currency="CNY"` 或 `"USD"`）；A 股以人民币交易并编制财报（`CNY`）。运行 `anchors.py` 及计算市值、EV、每股指标与三把财务镜头时，必须显式传入 `--listing-currency`、`--financial-currency` 及对应汇率（`--listing-fx-rate`、`--fx-rate`），**严禁把港币市值/股价与人民币报表金额按 1:1 混算或套错汇率**。
   - **A+H 双重上市股本对齐**：对 A+H 两地上市公司，总市值与稀释总股本必须覆盖全部已发行股份（A 股 + H 股总和，并参考 `dalton_cnhk.ask(query="AH溢价")` 核对两地价差），与合并财务报表口径保持一致。
4. **无历史 Point-in-Time（`as-of`）保证**：
   - `dalton_cnhk` 的日期窗口仅过滤交易日或报告期，不代表历史某时点可见的未重述版本；涉及历史回测或跨期对比时需结合法定公告发布日期（`filed` / `date`）核实。<!-- DALTON_CAP_ELSE -->## 12. 港股与 A 股数据口径与核验纪律

针对港股（HKEX）与 A 股（上交所/深交所/北交所）标的，采集公开数据与公告时必须严格执行以下三条口径规则：

1. **第三方财务汇总表属二手初值，核心数字必须回法定公告核实**：
   - 凡进入数字底表（`facts.md`）、财务镜头、财报点评或正式报告的核心财务数字（营业收入、毛利、营业利润、归母净利润、Non-IFRS/经调整利润、现金及定期存款、受限资金、理财/FVPL、有息负债、总股本、分红与实际回购金额），必须通过 `web_search` 与港交所披露易（`site:hkexnews.hk`）、巨潮资讯（cninfo）或交易所官网获取法定定期报告与业绩公告原文核实。
2. **复权、分红、拆股与币种核对**：
   - 核对区间涨跌幅与历史股东回报时，必须核实前/后复权状态及区间内的现金分红、送转股、拆股/合股除权。
   - **交易币种与报表币种严格分离**：港股大量公司以港币交易（`listing_currency="HKD"`）、以人民币或美元编制财报（`financial_currency="CNY"` 或 `"USD"`）；A 股以人民币交易并编制财报（`CNY`）。计算市值、EV、每股指标与财务镜头时，必须显式传入 `--listing-currency`、`--financial-currency` 及对应汇率，**严禁把港币市值/股价与人民币报表金额按 1:1 混算或套错汇率**。
   - **A+H 双重上市股本对齐**：对 A+H 两地上市公司，总市值与稀释总股本必须覆盖全部已发行股份（A 股 + H 股总和），与合并财务报表口径保持一致。
3. **以法定公告发布日做历史对照**：涉及历史回测或跨期对比时需结合法定公告发布日期核实，避免引入事后重述口径。<!-- /DALTON_CAP --><!-- DALTON_CAP:data_jobs -->

---

## 13. 市场状态与仓位拥挤度（`dalton_market_regime`）口径纪律

调用 `dalton_market_regime`（`snapshot` / `us_topbottom` / `crowding` / `cn_leverage`）引用市场状态、美股顶部/底部框架、指数拥挤度与 A 股杠杆监控时，必须严格遵守以下三条规则：

1. **二手读数必须标注数据日期（`as_of` / `date` / `trade_date`）**：
   - `dalton_market_regime` 读取 Dalton 市场监控数据任务的产物（`document_id` 为 `regime:<op>:<date>`，`identity="derived"`，`publisher="OpenClaw"` 为兼容保留的来源字段值）。引用任何读数时必须写明实际数据日期（如 `signals.json` 的 `date`、`as_of` 各分项日期、拥挤度的 `trade_date` 或去杠杆信号的 `date`）；返回 `stale=true` 时，正文还须注明数据滞后情况，具体告警说明放进 `## 附注`（不在正文写 `stale=true` 或原样贴 `warnings`）。
2. **顶部和底部的“阶段（`stage`）”是框架状态，不是预测**：
   - `us_topbottom`（`top_framework` / `bottom_framework`）中的 `stage`（如“无信号”、“预警”等）与 `summary` 仅代表监控框架当前所处的条件状态，绝不是对未来走势的概率预测，**严禁将其写成或解读为“上涨概率”或“下跌概率”**。
3. **拥挤度 `probability_pct` 属于源站统计，必须原样标注来源**：
   - `crowding` 返回的 `probability_direction`、`probability_pct` 与 `probability_horizon_days` 是源站（LeguLegu 乐估乐股历史分位回测）给出的历史统计值，引用时必须原样标注来源与统计口径，不得包装成我们自己的模型预测。<!-- /DALTON_CAP --><!-- DALTON_CAP:community_sources -->

---

## 14. 社区与员工评论证据（`dalton_community`：`xueqiu` / `employee` / `last30days`）

使用 `dalton_community`（`xueqiu` / `employee` / `last30days`）等社区与员工评价来源时，必须严格遵守以下五条规则：

1. **只算情绪和线索，不算事实**：社区发帖、散户/KOL 讨论与匿名员工评论一律归入情绪信号与调研线索，绝不作为已验证的事实证据。
2. **引用必须写平台、日期和原帖 URL**：每次引用社区帖子或员工评论，必须同时注明来源平台（`platform`）、发帖日期（`date`）与原帖链接（`url`）。
3. **Blind 第 31 条以后的正文不能当证据**：Blind 免费接口从第 31 条评论起正文为锁死占位文本（lorem ipsum / `body_locked: true`），严禁将第 31 条以后的正文当作员工观点或证据引用；被锁定的记录（第 31 条以后）仅可用于统计评分等元数据，**不能**用于做正文词频统计（正文词频只能来自未锁定的前 30 条真实正文）。
4. **Polymarket 只算市场定价信号**：`last30days` 返回的 Polymarket 赔率与成交量仅代表预测市场当前的概率定价信号，不算事实证据或基本面定论。
5. **财务数字要回到公告核对**：社区帖子或评论中提及的任何营收、利润、订单、指引或估值数字，必须回到公司法定公告（SEC / 巨潮 `dalton_cnhk` / 港交所披露易）原文核对，禁止直接引用社区帖子的财务数字。<!-- /DALTON_CAP --><!-- DALTON_CAP:alphaengine -->

---

## 15. 机构会议 / 个人会议（AlphaEngine 1.1.0）

调用 `dalton_alphaengine` 检索与读取机构会议、个人会议、专家库及录制任务时，必须遵守以下五条规则：

1. **浏览本机构最新会议（无关键词模式）**：
   - `search_library` 的 `query` 不再必填：浏览本机构最新入库会议时，不传 `query`，调用 `dalton_alphaengine.search_library(params={"meeting_scope": "institution", "sort": "newest", "limit": 20})`（个人会议传 `meeting_scope="personal"`，或传 `document_categories=["institution_meetings"|"personal_meetings"]`；`meeting_scope` 不能与互斥的分类混传，否则报 `E_SCOPE_CONFLICT`）。
   - 无关键词时默认 `sort="newest"`（也允许显式 `sort="relevance"`）；**一旦传入有效关键词（顶层 `query`、`params.query` 或 `ticker` 折叠后的关键词），只允许 `sort="relevance"`**（传 `"newest"` 会报 `E_QUERY_SORT`）。
2. **按关键词、标题检索与行业筛选（不依赖上游公司/地区/自选标签）**：
   - 按公司检索统一使用关键词 `query`（公司名 + ticker），必要时配合标题检索 `params={"search_in": "title"}`；机构会议浏览用 `meeting_scope` + 日期（`start`/`end`）+ 关键词 `query`；文档搜索按行业过滤用 `params.industry_names`（旧名 `industries`、`companies` 已废弃；`industry_ids` 仅用于录制任务 `list_recording_tasks`）。
   - 文档搜索统一用 `params.cursor`（游标）翻页（直到 `has_more=false`）：`search_in="title"` 可以翻页，继续翻页时必须保持相同的 `search_in`、`query`、日期与其他筛选条件，只加 `cursor`（否则报 `E_CURSOR_FILTER_MISMATCH`）；不能在 `search_library` 中传 `page` 或 `pages`。游标由 MCP（模型上下文协议）按约 15 分钟有效期和筛选条件校验；采集脚本只在同一轮内使用游标，跨轮按日期从覆盖边界续采。
3. **查录制中 / 失败的任务与状态**：
   - 用 `operation="list_recording_tasks"` 查询机构或个人录制任务列表（参数：`params={"meeting_scope": "institution"|"personal", "page": 1, "limit": 100, "date_from": ..., "date_to": ..., "query": ...}`，可选 `industry_ids`、`source_ids`、`states`；分页用 `page`/`next_page`，日期按成对 `date_from`/`date_to` 传且支持未来排期日期，不套用历史文档截断到今天的规则）。
   - 用 `operation="get_recording_status"`（可选 `params={"meeting_scope": "institution"|"personal"}`）查当前正在录制的任务状态，或用 `operation="get_recording_task"`（必传 `params={"roadshow_id": ...}`）查单个录制任务详情。
   - **录制任务尚未入库成文**：`list_recording_tasks` / `get_recording_status` / `get_recording_task`（以及 `get_document_info`、`list_attachments`）不生成研究文档 `_sources`，严禁把录制任务的 `roadshow_id` / 任务 `id` 拼成 `alphaengine:<id>` 冒充已入库研究文档引用。
4. **按字段独立分页读取正文（`content_field`）与完整字符串 ID**：
   - AlphaEngine 的 `doc_id` 是不透明字符串（如 `"290001790954279_inst_134249"`），全链路必须原样保留完整字符串，严禁转整数、截断 `_inst_` 后缀或携带首尾空白。
   - `operation="get_document"` 的 `params.content_field` 仅接受 7 个枚举值：`"auto"`（默认）| `"original_text"`（原文/转录）| `"content"`（正文）| `"digest"`（摘要）| `"digest_cn"`（中文摘要）| `"main_point"`（要点）| `"question_answer"`（问答）（映射：摘要 → `digest`/`digest_cn`，要点 → `main_point`，问答 → `question_answer`，原文/转录 → `original_text`；`available_content_fields` 中可能出现的 `full_content`/`text`/`markdown` 仅为长度信息，不能作为 `content_field` 请求，否则触发 `E_BAD_CONTENT_FIELD`）。
   - `get_document` 实际返回 `metadata.doc_id`、`content_field`、`available_content_fields`（字段名→字符长度映射）、`warning`、`next_offset`、`complete`、`content_sha256`（**无顶层 `doc_id`，也无 `has_more`**）：当所选字段为空时返回 `warning` 与 `available_content_fields`，不得推断整篇文档为空，应改传有字符数的合法 `content_field`（如 `original_text`、`digest`、`main_point` 或 `question_answer`）；同一分页序列必须固定同一个 `content_field` 按 `next_offset` 续读，直到 `complete=true` 或 `next_offset` 为空，并核对 `content_sha256`。
5. **发布日期、入库排序时间、资料发布方与录制归属的严格区分**：
   - `start`/`end`（`date_from`/`date_to`）按文档发布时间 **`publish_time`** 筛选；**`rank_date`** 是上游入库排序时间（仅精确到秒，**不是会议开始时间**），`sort="newest"` 必须保留上游返回顺序，严禁在本地按 `publish_time` 二次重排。
   - **`source_names` / `sources`** 表示资料发布方（如券商或第三方研究机构名称），而 **`meeting_scope`** 与返回条目中的 **`institution_meeting_flag` / `personal_meeting_flag`** 才表示本机构或个人录制归属，严禁将资料发布方与本机构录制归属混为一谈。<!-- /DALTON_CAP -->
<!-- DALTON_CAP_ELSE -->
---

## 10. 合规口径（全文照录）

<!-- DALTON_CAP:guidepoint|alphaengine -->> 专家访谈、管理层交流（包括转入基金 wiki 的材料）以及 Guidepoint 的检索结果，都已经过用户的合规流程，可以使用（2026-10-15 确认，2026-10-18 owner 再次确认范围包括 Guidepoint）。这包括以公司在职员工口吻发言的专家，以及高管小范围交流。照常使用，不要自行以"重大非公开信息"为由排除。
>
> 引用时写日期和专家身份（写身份，不写姓名），并注明可靠性（已证实、被反驳、互相矛盾）。专家给出的经营数字，标为"单一来源估计"，与公司披露和卖方数据分开写。
>
> Guidepoint 原文引用不超过 20 个词，并附 `source_attribution`；不得用于 KYC 或合规筛查。

适用范围已定：wiki 里的专家访谈和管理层交流、AlphaEngine 里的专家和调研纪要、Guidepoint 检索结果，一律可用并标专家身份。<!-- DALTON_CAP_ELSE -->> 公开渠道或用户提供的专家访谈、行业会议纪要与管理层交流材料，引用时须写明日期和受访者身份（写身份，不写姓名），并注明可靠性（已证实、被反驳、互相矛盾）。专家给出的经营数字，标为"单一来源估计"，与公司披露和卖方数据分开写。<!-- /DALTON_CAP -->

---

## 11. 原文引用上限（Verbatim Quote Limits）

<!-- DALTON_CAP:guidepoint -->- **Guidepoint 专家材料**：单次直接原文引用**不超过 20 个英文词**（或等长中文），且必须附带 `source_attribution`（专家职位/公司身份 + 访谈日期，不写姓名）。
<!-- /DALTON_CAP -->- **<!-- DALTON_CAP:guidepoint -->其他<!-- /DALTON_CAP -->受版权保护的研报与纪要**：直接原文引用**不超过连续 3 句话**；超出部分必须使用分析性转述并标注来源身份与日期。

---

<!-- DALTON_CAP:researchdata_bridge -->## 12. 港股与 A 股（`cn-hk`）数据口径与核验纪律

针对港股（HKEX）与 A 股（上交所/深交所/北交所）标的，调用 `researchdata.finance(route="cn-hk", ...)` 时必须严格执行以下四条口径规则：

1. **平台财务表属二手初值，核心数字必须回法定公告核实**：
   - `researchdata.finance(route="cn-hk", operation="ask", query=..., limit=...)` 返回的利润表、资产负债表、现金流量表、财务指标、估值与分红回购汇总（底层源自 AkShare、东方财富、同花顺、新浪、腾讯等公开聚合接口）均属于**二手数据，仅可作为初筛与初值线索**。
   - 凡进入数字底表（`facts.md`）、财务镜头、财报点评或正式报告的**核心财务数字**（营业收入、毛利、营业利润、归母净利润、Non-IFRS/经调整利润、现金及定期存款、受限资金、理财/FVPL、有息负债、总股本、分红与实际回购金额），必须调用 `researchdata.finance(route="cn-hk", operation="filings", ticker=..., start=..., end=..., limit=...)` 获取巨潮资讯（cninfo）法定公告 PDF（`pdf_link`）或原文核实。
   - **港股披露易（HKEXnews）退路**：查不到，或者需要仅英文版的公告时，再用 `web_search` 查 `site:hkexnews.hk`。
2. **Bridge 参数 Schema 与代码格式约束**：
   - `cn-hk` 只用 `operation`（`"ask"` 或 `"filings"`）、`ticker`、`query`、`start`（`YYYY-MM-DD`）、`end`（`YYYY-MM-DD`）、`limit`（`1..100`）。
   - `operation="filings"` 必传 `ticker`、`start`、`end`：`filings` 的 `end` 不得晚于当天（`TODAY`），否则整次调用失败（返回 `ok: false`）；当检索窗口终点做跨日外推（如 `end_plus_1d`）时，必须取 `end=min(end_plus_1d, TODAY)`。`ticker` 必须传**纯数字代码**——港股传 **5 位零填充数字**（如 `"00700"`、`"03690"`、`"09988"`），A 股传 **6 位纯数字**（如 `"600519"`、`"300750"`、`"000858"`），**不得带 `.HK` / `.SS` / `.SZ` 后缀**。
   - `operation="ask"` 必传自然语言 `query`，每次调用只查**单一意图**（不要在同一条 query 中拼接多个意图）：在 `query` 中写明 5 位港股代码、6 位 A 股代码或中文简称及单一意图；其中资金流类查询必须带具体日期（如 `"宁德时代 300750 2026-10-21 主力资金净流入和成交额"`），两融、龙虎榜、十大股东、分红、回购、三表与 AH 溢价等各自单独调用一条 `ask`（如 `"00700 港股利润表"`、`"00700 港股资产负债表"`、`"600519 2026-10-21 两融"`、`"600519 2026-10-21 龙虎榜"`、`"600519 十大股东"`、`"00700 分红"`、`"00700 回购"`、`"AH溢价"`）。
3. **复权、分红、拆股、资金流回退口径与币种核对**：
   - **`ask` 返回的 `summary` 与回退口径核查**：必须读取 `ask` 返回的 `summary` 和实际来源（`plan.source`）；例如东财资金流接口失败时会自动退到同花顺**当日即时**口径并在 `summary` 里注明，成稿必须标注实际口径，若拿不到指定历史日的数据就如实写明缺口，不得把即时/最新值当作窗口内历史日终数。
   - **回报与复权口径**：核对区间涨跌幅与历史股东回报时，必须核实前/后复权状态（`cn-hk` 底层 A 股日线默认前复权 `qfq`，港股日线默认不复权；当触发腾讯/新浪/东财跨源回退时，必须检查返回中的 `plan.source` 并在底稿注明复权口径），同时核查区间内的现金分红、送转股、拆股/合股除权。
   - **交易币种与报表币种严格分离**：港股大量公司以港币交易（`listing_currency="HKD"`）、以人民币或美元编制财报（`financial_currency="CNY"` 或 `"USD"`）；A 股以人民币交易并编制财报（`CNY`）。运行 `anchors.py` 及计算市值、EV、每股指标与三把财务镜头时，必须显式传入 `--listing-currency`、`--financial-currency` 及对应汇率（`--listing-fx-rate`、`--fx-rate`），**严禁把港币市值/股价与人民币报表金额按 1:1 混算或套错汇率**。
   - **A+H 双重上市股本对齐**：对 A+H 两地上市公司，总市值与稀释总股本必须覆盖全部已发行股份（A 股 + H 股总和，并参考 `operation="ask", query="AH溢价"` 核对两地价差），与合并财务报表口径保持一致。
4. **无历史 Point-in-Time（`as-of`）保证**：
   - `cn-hk` 的日期窗口仅过滤交易日或报告期，不代表历史某时点可见的未重述版本；涉及历史回测或跨期对比时需结合法定公告发布日期（`filed` / `date`）核实。

---

## 13. 市场状态与仓位拥挤度（`market-regime`）口径纪律

调用 `researchdata.macro(route="market-regime", operation="snapshot"|"us_topbottom"|"crowding"|"cn_leverage")` 引用市场状态、美股顶部/底部框架、指数拥挤度与 A 股杠杆监控时，必须严格遵守以下三条规则：

1. **二手读数必须标注数据日期（`as_of` / `date` / `trade_date`）**：
   - `market-regime` 读取 Dalton 市场监控数据任务的产物（`document_id` 为 `regime:<op>:<date>`，`identity="derived"`，`publisher="OpenClaw"` 为兼容保留的来源字段值）。引用任何读数时必须写明实际数据日期（如 `signals.json` 的 `date`、`as_of` 各分项日期、拥挤度的 `trade_date` 或去杠杆信号的 `date`）；返回 `stale=true` 时，正文还须注明数据滞后情况，具体告警说明放进 `## 附注`（不在正文写 `stale=true` 或原样贴 `warnings`）。
2. **顶部和底部的“阶段（`stage`）”是框架状态，不是预测**：
   - `us_topbottom`（`top_framework` / `bottom_framework`）中的 `stage`（如“无信号”、“预警”等）与 `summary` 仅代表监控框架当前所处的条件状态，绝不是对未来走势的概率预测，**严禁将其写成或解读为“上涨概率”或“下跌概率”**。
3. **拥挤度 `probability_pct` 属于源站统计，必须原样标注来源**：
   - `crowding` 返回的 `probability_direction`、`probability_pct` 与 `probability_horizon_days` 是源站（LeguLegu 乐估乐股历史分位回测）给出的历史统计值，引用时必须原样标注来源与统计口径，不得包装成我们自己的模型预测。

---

## 14. 社区与员工评论证据（`xueqiu` / `employee` / `last30days`）

使用 `researchdata.community(route="xueqiu"|"employee"|"last30days", ...)` 等社区与员工评价来源时，必须严格遵守以下五条规则：

1. **只算情绪和线索，不算事实**：社区发帖、散户/KOL 讨论与匿名员工评论一律归入情绪信号与调研线索，绝不作为已验证的事实证据。
2. **引用必须写平台、日期和原帖 URL**：每次引用社区帖子或员工评论，必须同时注明来源平台（`platform`）、发帖日期（`date`）与原帖链接（`url`）。
3. **Blind 第 31 条以后的正文不能当证据**：Blind 免费接口从第 31 条评论起正文为锁死占位文本（lorem ipsum / `body_locked: true`），严禁将第 31 条以后的正文当作员工观点或证据引用；被锁定的记录（第 31 条以后）仅可用于统计评分等元数据，**不能**用于做正文词频统计（正文词频只能来自未锁定的前 30 条真实正文）。
4. **Polymarket 只算市场定价信号**：`last30days` 返回的 Polymarket 赔率与成交量仅代表预测市场当前的概率定价信号，不算事实证据或基本面定论。
5. **财务数字要回到公告核对**：社区帖子或评论中提及的任何营收、利润、订单、指引或估值数字，必须回到公司法定公告（SEC / 巨潮 `cn-hk` / 港交所披露易）原文核对，禁止直接引用社区帖子的财务数字。<!-- DALTON_CAP_ELSE -->## 12. 港股与 A 股数据口径与核验纪律

针对港股（HKEX）与 A 股（上交所/深交所/北交所）标的，采集公开数据与公告时必须严格执行以下三条口径规则：

1. **第三方财务汇总表属二手初值，核心数字必须回法定公告核实**：
   - 凡进入数字底表（`facts.md`）、财务镜头、财报点评或正式报告的核心财务数字（营业收入、毛利、营业利润、归母净利润、Non-IFRS/经调整利润、现金及定期存款、受限资金、理财/FVPL、有息负债、总股本、分红与实际回购金额），必须通过 `web_search` 与港交所披露易（`site:hkexnews.hk`）、巨潮资讯（cninfo）或交易所官网获取法定定期报告与业绩公告原文核实。
2. **复权、分红、拆股与币种核对**：
   - 核对区间涨跌幅与历史股东回报时，必须核实前/后复权状态及区间内的现金分红、送转股、拆股/合股除权。
   - **交易币种与报表币种严格分离**：港股大量公司以港币交易（`listing_currency="HKD"`）、以人民币或美元编制财报（`financial_currency="CNY"` 或 `"USD"`）；A 股以人民币交易并编制财报（`CNY`）。计算市值、EV、每股指标与财务镜头时，必须显式传入 `--listing-currency`、`--financial-currency` 及对应汇率，**严禁把港币市值/股价与人民币报表金额按 1:1 混算或套错汇率**。
   - **A+H 双重上市股本对齐**：对 A+H 两地上市公司，总市值与稀释总股本必须覆盖全部已发行股份（A 股 + H 股总和），与合并财务报表口径保持一致。
3. **以法定公告发布日做历史对照**：涉及历史回测或跨期对比时需结合法定公告发布日期核实，避免引入事后重述口径。<!-- /DALTON_CAP --><!-- DALTON_CAP:alphaengine -->

---

## 15. 机构会议 / 个人会议（AlphaEngine 1.1.0）

调用 `researchdata.research(route="alphaengine", ...)` 检索与读取机构会议、个人会议、专家库及录制任务时，必须遵守以下五条规则：

1. **浏览本机构最新会议（无关键词模式）**：
   - `search_library` 的 `query` 不再必填：浏览本机构最新入库会议时，不传 `query`，调用 `research(route="alphaengine", operation="search_library", params={"meeting_scope": "institution", "sort": "newest", "limit": 20})`（个人会议传 `meeting_scope="personal"`，或传 `document_categories=["institution_meetings"|"personal_meetings"]`；`meeting_scope` 不能与互斥的分类混传，否则报 `E_SCOPE_CONFLICT`）。
   - 无关键词时默认 `sort="newest"`（也允许显式 `sort="relevance"`）；**一旦传入有效关键词（顶层 `query`、`params.query` 或 `ticker` 折叠后的关键词），只允许 `sort="relevance"`**（传 `"newest"` 会报 `E_QUERY_SORT`）。
2. **按关键词、标题检索与行业筛选（不依赖上游公司/地区/自选标签）**：
   - 按公司检索统一使用关键词 `query`（公司名 + ticker），必要时配合标题检索 `params={"search_in": "title"}`；机构会议浏览用 `meeting_scope` + 日期（`start`/`end`）+ 关键词 `query`；文档搜索按行业过滤用 `params.industry_names`（旧名 `industries`、`companies` 已废弃；`industry_ids` 仅用于录制任务 `list_recording_tasks`）。
   - 文档搜索统一用 `params.cursor`（游标）翻页（直到 `has_more=false`）：`search_in="title"` 可以翻页，继续翻页时必须保持相同的 `search_in`、`query`、日期与其他筛选条件，只加 `cursor`（否则报 `E_CURSOR_FILTER_MISMATCH`）；不能在 `search_library` 中传 `page` 或 `pages`。游标由 MCP（模型上下文协议）按约 15 分钟有效期和筛选条件校验；采集脚本只在同一轮内使用游标，跨轮按日期从覆盖边界续采。
3. **查录制中 / 失败的任务与状态**：
   - 用 `operation="list_recording_tasks"` 查询机构或个人录制任务列表（参数：`params={"meeting_scope": "institution"|"personal", "page": 1, "limit": 100, "date_from": ..., "date_to": ..., "query": ...}`，可选 `industry_ids`、`source_ids`、`states`；分页用 `page`/`next_page`，日期按成对 `date_from`/`date_to` 传且支持未来排期日期，不套用历史文档截断到今天的规则）。
   - 用 `operation="get_recording_status"`（可选 `params={"meeting_scope": "institution"|"personal"}`）查当前正在录制的任务状态，或用 `operation="get_recording_task"`（必传 `params={"roadshow_id": ...}`）查单个录制任务详情。
   - **录制任务尚未入库成文**：`list_recording_tasks` / `get_recording_status` / `get_recording_task`（以及 `get_document_info`、`list_attachments`）不生成研究文档 `_sources`，严禁把录制任务的 `roadshow_id` / 任务 `id` 拼成 `alphaengine:<id>` 冒充已入库研究文档引用。
4. **按字段独立分页读取正文（`content_field`）与完整字符串 ID**：
   - AlphaEngine 的 `doc_id` 是不透明字符串（如 `"290001790954279_inst_134249"`），全链路必须原样保留完整字符串，严禁转整数、截断 `_inst_` 后缀或携带首尾空白。
   - `operation="get_document"` 的 `params.content_field` 仅接受 7 个枚举值：`"auto"`（默认）| `"original_text"`（原文/转录）| `"content"`（正文）| `"digest"`（摘要）| `"digest_cn"`（中文摘要）| `"main_point"`（要点）| `"question_answer"`（问答）（映射：摘要 → `digest`/`digest_cn`，要点 → `main_point`，问答 → `question_answer`，原文/转录 → `original_text`；`available_content_fields` 中可能出现的 `full_content`/`text`/`markdown` 仅为长度信息，不能作为 `content_field` 请求，否则触发 `E_BAD_CONTENT_FIELD`）。
   - `get_document` 实际返回 `metadata.doc_id`、`content_field`、`available_content_fields`（字段名→字符长度映射）、`warning`、`next_offset`、`complete`、`content_sha256`（**无顶层 `doc_id`，也无 `has_more`**）：当所选字段为空时返回 `warning` 与 `available_content_fields`，不得推断整篇文档为空，应改传有字符数的合法 `content_field`（如 `original_text`、`digest`、`main_point` 或 `question_answer`）；同一分页序列必须固定同一个 `content_field` 按 `next_offset` 续读，直到 `complete=true` 或 `next_offset` 为空，并核对 `content_sha256`。
5. **发布日期、入库排序时间、资料发布方与录制归属的严格区分**：
   - `start`/`end`（`date_from`/`date_to`）按文档发布时间 **`publish_time`** 筛选；**`rank_date`** 是上游入库排序时间（仅精确到秒，**不是会议开始时间**），`sort="newest"` 必须保留上游返回顺序，严禁在本地按 `publish_time` 二次重排。
   - **`source_names` / `sources`** 表示资料发布方（如券商或第三方研究机构名称），而 **`meeting_scope`** 与返回条目中的 **`institution_meeting_flag` / `personal_meeting_flag`** 才表示本机构或个人录制归属，严禁将资料发布方与本机构录制归属混为一谈。<!-- /DALTON_CAP -->
<!-- /DALTON_CAP -->