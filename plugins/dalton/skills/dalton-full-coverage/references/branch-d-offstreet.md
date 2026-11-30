# 支线 D：场外信号与一线体验验证（`branch-d-offstreet.md`）

本支线输出 `research/<D>-fc/ed.md`，正文引用统一使用 `[引用1]`…`[引用N]`，与文末 `## 引用` 节一一对应。重点服务 **Q2、Q4、Q6、Q7、Q8、Q11、Q12**（具体以 `research/<D>-fc/questions.md` 分工为准）。动手前必读 `references/branch-common.md`。

> **核心定位**：搜集公司官方披露不愿细说、卖方常规研报也很少覆盖的一线场外信号——产业从业者、在职/离职员工、终端真实用户、开发者与专业机构投资者的反馈，并按公司属性（`profile="toc"` 面向消费者 vs `profile="tob"` 面向企业）产出结构化验证表。
> **证据边界**：场外与社区内容仅作为经营趋势、文化与口碑的**交叉验证与视角证据**，绝不作为目标公司财务数字的来源。

---

## 产出章节结构（D1–D9，按顺序撰写）

### D1. X（Twitter）专业投资者与产业一线讨论
- 检索关于目标公司代码（`$TICKER`）、核心产品名及高管的讨论（若有 `x_api` 工具则优先调用，否则通过公开检索获取）。
- **严格筛选**：只采信机构买方、行业资深从业者、独立深度研究员或客户/合作伙伴发布的有具体论据或一线观察的帖子；看线喊单、纯情绪宣泄的内容一律剔除。
- **逻辑边界**：合成式或公开检索不保证枚举完整，**严禁用“X 上没搜到某负面消息”来证明该风险不存在**。

### D2. 雪球与中文投资社区讨论（中概股、港股、A 股及全球科技龙头适用）
<!-- DALTON_CAP:batch4_connectors -->- <!-- DALTON_CAP:community_sources -->调用 `dalton_community.xueqiu(operation="posts", ticker=..., pages=2)`（港股传 5 位如 `"00700"`、`"06181"`，A 股传 `"SH600519"` / `"SZ300750"`）与 `dalton_community.xueqiu(operation="search", query=f"{公司名/TICKER}", pages=2)` 检索关于目标公司的深度分析帖与高赞财报拆解，对关键长帖调用 `operation="post"` 读全文、调用 `operation="comments"` 读高赞评论<!-- DALTON_CAP:cn_hk -->（若目标公司为港股或 A 股，按单一意图分别调用 `dalton_cnhk.ask(query=f"{code_or_name} 机构调研", limit=50)` 与 `dalton_cnhk.ask(query=f"{code_or_name} 股东户数", limit=50)` 采集机构调研纪要与股东户数变化）<!-- /DALTON_CAP -->。<!-- DALTON_CAP_ELSE -->通过 `web_search` 与 `web_fetch` 检索雪球及中文投资社区关于目标公司的深度分析帖与财报拆解（若为港股或 A 股，同步检索公开机构调研纪要与定期报告股东户数变化）。<!-- /DALTON_CAP -->
<!-- DALTON_CAP_ELSE -->- <!-- DALTON_CAP:researchdata_bridge -->调用 `researchdata.community(route="xueqiu", operation="posts", ticker=..., pages=2)`（港股传 5 位如 `"00700"`、`"06181"`，A 股传 `"SH600519"` / `"SZ300750"`）与 `researchdata.community(route="xueqiu", operation="search", query=f"{公司名/TICKER}", pages=2)` 检索关于目标公司的深度分析帖与高赞财报拆解，对关键长帖调用 `operation="post"` 读全文、调用 `operation="comments"` 读高赞评论（若目标公司为港股或 A 股，按单一意图分别调用 `researchdata.finance(route="cn-hk", operation="ask", query=f"{code_or_name} 机构调研", limit=50)` 与 `researchdata.finance(route="cn-hk", operation="ask", query=f"{code_or_name} 股东户数", limit=50)` 采集机构调研纪要与股东户数变化）。<!-- DALTON_CAP_ELSE -->通过 `web_search` 与 `web_fetch` 检索雪球及中文投资社区关于目标公司的深度分析帖与财报拆解（若为港股或 A 股，同步检索公开机构调研纪要与定期报告股东户数变化）。<!-- /DALTON_CAP -->
<!-- /DALTON_CAP -->- 重点提取：高水平个人/机构投资者对公司商业模式细节、渠道调研、分部拆算的独立推演，以及散户情绪拥挤度；引用时必须带平台、日期与原帖 URL。

### D3. 员工评价与组织文化信号（Glassdoor / Blind / 职场社区）
<!-- DALTON_CAP:batch4_connectors -->- <!-- DALTON_CAP:community_sources -->默认调用免费的 `dalton_community.employee(operation="blind", company=..., pages=2)` 与 `dalton_community.employee(operation="summary", company=..., pages=40)` 采集员工评价与聚合趋势（注意：Blind 第 31 条以后的锁死占位正文 `body_locked: true` / lorem ipsum 不得作为证据；付费源 `operation="indeed"` 与 `operation="glassdoor"` 默认关闭，**只有在用户明确要求时**才传 `allow_paid=True` 调用），<!-- DALTON_CAP_ELSE -->通过 `web_search` 与 `web_fetch` 检索 Glassdoor、Blind、Levels.fyi 等职场社区公开可见的员工评分与聚合评价趋势，<!-- /DALTON_CAP -->重点服务 **Q4（Good People：管理层与企业文化）**：
<!-- DALTON_CAP_ELSE -->- <!-- DALTON_CAP:researchdata_bridge -->默认调用免费的 `researchdata.community(route="employee", operation="blind", company=..., pages=2)` 与 `researchdata.community(route="employee", operation="summary", company=..., pages=40)` 采集员工评价与聚合趋势（注意：Blind 第 31 条以后的锁死占位正文 `body_locked: true` / lorem ipsum 不得作为证据；付费源 `operation="indeed"` 与 `operation="glassdoor"` 默认关闭，**只有在用户明确要求时**才传 `allow_paid=True` 调用），<!-- DALTON_CAP_ELSE -->通过 `web_search` 与 `web_fetch` 检索 Glassdoor、Blind、Levels.fyi 等职场社区公开可见的员工评分与聚合评价趋势，<!-- /DALTON_CAP -->重点服务 **Q4（Good People：管理层与企业文化）**：
<!-- /DALTON_CAP -->  - CEO 支持率、商业前景评分、薪酬与激励兑现度；
  - 研发与销售团队的人员流动方向（核心人才流向哪家竞对，或从哪家竞对挖人）；
  - 内部组织架构重组、官僚化/大公司病、一线员工对管理层战略（如 AI 转型、降本增效）真实执行情况的反馈。
- 若第三方职场站点受防爬限制只能获取聚合摘要，如实注明覆盖范围，不在单一站点上耗费过多检索预算。

<!-- DALTON_CAP:batch4_connectors -->### D4. 科技/行业社区与跨平台情绪聚合（<!-- DALTON_CAP:community_sources -->`dalton_community.last30days` / <!-- /DALTON_CAP -->HN / YouTube / StockTwits / Polymarket）
- <!-- DALTON_CAP:community_sources -->调用 `dalton_community.last30days(query=f"{公司名} {TICKER}", days=30)`（不传 `--search` 以自动启用 StockTwits）聚合 Reddit、X、YouTube、Hacker News、StockTwits 与 Polymarket 的近 30 天跨平台社区情绪与讨论焦点（Polymarket 仅作市场定价信号，不算事实证据），并配合检索垂直论坛及深度调查报道（排除公司公关通稿复述）。<!-- DALTON_CAP_ELSE -->通过 `web_search` 与 `x_search` 检索近 30 天 Hacker News、YouTube、StockTwits、垂直技术论坛及深度调查报道中的社区讨论焦点与市场情绪（排除公司公关通稿复述）。<!-- /DALTON_CAP -->
<!-- DALTON_CAP_ELSE -->### D4. 科技/行业社区与跨平台情绪聚合（<!-- DALTON_CAP:researchdata_bridge -->`last30days` / <!-- /DALTON_CAP -->HN / YouTube / StockTwits / Polymarket）
- <!-- DALTON_CAP:researchdata_bridge -->调用 `researchdata.community(route="last30days", query=f"{公司名} {TICKER}", days=30)`（不传 `--search` 以自动启用 StockTwits）聚合 Reddit、X、YouTube、Hacker News、StockTwits 与 Polymarket 的近 30 天跨平台社区情绪与讨论焦点（Polymarket 仅作市场定价信号，不算事实证据），并配合检索垂直论坛及深度调查报道（排除公司公关通稿复述）。<!-- DALTON_CAP_ELSE -->通过 `web_search` 与 `x_search` 检索近 30 天 Hacker News、YouTube、StockTwits、垂直技术论坛及深度调查报道中的社区讨论焦点与市场情绪（排除公司公关通稿复述）。<!-- /DALTON_CAP -->
<!-- /DALTON_CAP -->- 关注：公司内部战略转向、核心高管/技术骨干离职内幕、上下游合作伙伴关系变化、产品重大故障或客户维权事件。

### D5. 招聘与组织扩张/收缩先行信号
- 检索公司官网招聘页及主流招聘平台的在招岗位结构：
  - 总在招岗位数量趋势、职能分布（研发 vs 销售 vs 交付 vs 行政）、地域分布；
  - 特定新业务、特定技术栈或新海外市场的密集招聘（往往领先新产品/新区域商业化 2–3 个季度）；
  - 关键业务线停止招聘或裁员信号，验证是否与管理层在电话会上宣称的“加大投入/强劲增长”一致。

### D6. 知名机构持仓与资金筹码变动（13F / 港股与 A 股机构持仓交叉信号）
- **美股检索规则**：<!-- DALTON_CAP:researchdata_bridge -->按机构维度查询使用 `dalton-13f-tracker`（`.agents/skills/dalton-13f-tracker/scripts/13f_skill.py`），**不能按个股反查全部持有人**。先从 C 支线的 `SC 13D/13G` 披露、过往知名长期股东名单或同风格对冲基金名单中确定 3–6 家代表性机构，再核查它们最近两个季度对本公司的加减仓方向与仓位权重变化。<!-- DALTON_CAP_ELSE -->结合 `dalton_sec` 检索 `SC 13D/13G`、`DEF 14A` 主要股东披露及公开 13F 季报信息（`web_search`），先确定 3–6 家代表性长期机构或同风格基金，再核查它们最近两个季度对本公司的加减仓方向与仓位权重变化。<!-- /DALTON_CAP -->
<!-- DALTON_CAP:batch4_connectors -->- **港股与 A 股检索规则<!-- DALTON_CAP:cn_hk -->（`dalton_cnhk`）**：按单一意图分别调用 `dalton_cnhk.ask(...)` 查询十大股东（`query=f"{code_or_name} 十大股东"`）、基金持仓（`query=f"{code_or_name} 基金持仓"`）、带具体日期的资金流向（如 `query="宁德时代 300750 2026-10-21 主力资金净流入和成交额"`）与两融（`query=f"{code_or_name} {as_of} 两融"`），梳理十大股东/十大流通股东进出、公募基金与北向/港股通持仓变化、融资融券及龙虎榜/大宗交易筹码信号（读取返回 `summary` 与来源，核查是否触发同花顺即时口径回退），并回定期报告股东章节核实核心持仓数据。<!-- DALTON_CAP_ELSE -->**：结合定期报告股东章节、交易所公开披露及 `web_search`，梳理十大股东/十大流通股东进出、公募基金与北向/港股通持仓变化、融资融券及大宗交易筹码信号，核心持仓数据一律回法定定期报告核实。<!-- /DALTON_CAP -->
<!-- DALTON_CAP_ELSE -->- **港股与 A 股检索规则<!-- DALTON_CAP:researchdata_bridge -->（`route="cn-hk"`）**：按单一意图分别调用 `researchdata.finance(route="cn-hk", operation="ask", ...)` 查询十大股东（`query=f"{code_or_name} 十大股东"`）、基金持仓（`query=f"{code_or_name} 基金持仓"`）、带具体日期的资金流向（如 `query="宁德时代 300750 2026-10-21 主力资金净流入和成交额"`）与两融（`query=f"{code_or_name} {as_of} 两融"`），梳理十大股东/十大流通股东进出、公募基金与北向/港股通持仓变化、融资融券及龙虎榜/大宗交易筹码信号（读取返回 `summary` 与来源，核查是否触发同花顺即时口径回退），并回定期报告股东章节核实核心持仓数据。<!-- DALTON_CAP_ELSE -->**：结合定期报告股东章节、交易所公开披露及 `web_search`，梳理十大股东/十大流通股东进出、公募基金与北向/港股通持仓变化、融资融券及大宗交易筹码信号，核心持仓数据一律回法定定期报告核实。<!-- /DALTON_CAP -->
<!-- /DALTON_CAP -->- 若无明确的目标机构名单，写明原因并简要带过，不强行编造。

### D7. 终端体验与一线信号表（按 `profile` 二选一，核心必做）

根据启动参数 `profile`（`toc` 或 `tob`）选择对应表格（备忘录附录将直接引用此表）：

#### 选项 A：当 `profile="toc"`（面向消费者公司）——多平台产品体验评分表
采集 App Store / Google Play 评论、主流消费评测平台、社交平台与垂直论坛的用户真实反馈，按以下五个维度输出交叉验证表：
- **硬性确认规则**：**至少 2 个及以上独立平台互相印证的结论才标为“已确认（🟢）”，单一平台出现的孤证标为“单源待验（🔴）”**；正面与负面高频词必须同时列出。

| 评估维度 | 正面高频反馈词与具体表现 | 负面高频痛点与具体表现 | 覆盖印证平台数 | 近 6–12 个月口碑趋势（改善/持平/恶化） | 确认状态（🟢≥2平台 / 🔴单源） |
|---|---|---|---|---|---|
| 产品质量 / 核心体验 | | | | | |
| 价格感知 / 性价比 | | | | | |
| 客户服务 / 响应效率 | | | | | |
| 履约 / 交付 / 稳定性 | | | | | |
| 售后 / 退换 / 续费意愿 | | | | | |

#### 选项 B：当 `profile="tob"`（面向企业公司）——从业者与开发者一线信号表
采集企业 IT 采购者、系统集成商（SI/渠道伙伴）、开发者社区（GitHub star/issue/release 活跃度、Hacker News、Reddit/技术博客公开索引）与招投标公开信息，输出以下五维信号表：

| 评估维度 | 正面信号（采用/扩容/好评证据） | 负面信号（流失/替换/吐槽证据） | 信源平台与样本数 | 近 6–12 个月趋势 | 对 Q1/Q2/Q7 假设的印证结论 |
|---|---|---|---|---|---|
| 客户采用与新签（Adoption） | | | | | |
| 竞品替换方向（Win / Loss / Rip-and-Replace） | | | | | |
| 招投标与大单动向（RFPs & Enterprise Deals） | | | | | |
| 集成商与渠道商口碑（Partner & SI Feedback） | | | | | |
| 开发者生态与技术活跃度（GitHub / Dev Community） | | | | | |

### D8. 逐题证据小结与缺口
- 按 `references/branch-common.md` 第四节格式，汇总 Q2、Q4、Q6、Q7、Q8、Q11、Q12 的场外证据、最强反证与未决缺口。

### D9. 引用与完成标记
- 在文末 `## 引用` 节按 `[引用1]`…`[引用N]` 顺序列出全部引用（写明平台、作者/账号、发布日期、原帖 URL 或归档定位，与正文一一对应），末行写 `<!-- 完成 -->`。
