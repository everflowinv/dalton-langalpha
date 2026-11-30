# 支线 B：卖方、内部认知与专家访谈（`branch-b-sellside-expert.md`）

本支线输出 `research/<D>-fc/eb.md`，正文引用统一使用 `[引用1]`…`[引用N]`，与文末 `## 引用` 节一一对应。重点服务 **Q3、Q4、Q5、Q7、Q8、Q9、Q10、Q12**（具体以 `research/<D>-fc/questions.md` 分工为准）。动手前必读 `references/branch-common.md`。

---

## 产出章节结构（B1–B7，按顺序撰写）

<!-- DALTON_CAP:alphaengine -->### B1. AlphaEngine 卖方研报与纪要精读
1. **按需分别查词典过滤器（切勿混用）**：
<!-- DALTON_CAP:batch4_connectors -->   - 友好文档大类：`dalton_alphaengine.list_filters(params={"filter_type": "categories"})`（无参 `list_filters()` 仅返回 `categories`，可直接用于 `params.document_categories`）；
   - 细粒度二级分类 `type_ids`：`dalton_alphaengine.list_filters(params={"filter_type": "document_types", "document_code": "summary"})`；
   - 行业词典（用于文档搜索 `industry_names`，`industry_ids` 仅用于录制任务，均不是 `type_ids`）：`dalton_alphaengine.list_filters(params={"filter_type": "industries"})`。
2. **按类别分次检索**：每次只查一个类别（外资深度报告 `foreign_report`、卖方研报与点评 `sell_side_report`/`sell_side_comment`、会议/调研纪要 `meeting_minutes`、本机构会议 `institution_meetings`、专家库 `expert_library` 分开检索，避免 `institution_meetings` 与非会议分类同用触发 `E_SCOPE_CONFLICT`），调用 `dalton_alphaengine.search_library(query=..., start=..., end=..., params={"document_categories": [...], "sort": "relevance"})`（或传 `type_ids`；时间范围通过顶层 `start` 与 `end` 传入，默认覆盖过去 12 个月；有关键词时 `sort` 必须为 `"relevance"`）。
3. **核心结论必须 `get_document` 读全文**：`search_library` 仅用于召回，严禁只看标题或 snippet 下结论。专家库或机构会议材料可先调用 `dalton_alphaengine.get_document_info` 查看文档类型、页数与已读状态，再挑出 6–10 篇代表性多空研报与纪要调用 `dalton_alphaengine.get_document`（`content_field` 仅接受 `"auto"|"original_text"|"content"|"digest"|"digest_cn"|"main_point"|"question_answer"`，按 `next_offset` 续读直到 `complete=true` 或 `next_offset` 为空）读取正文；注意基础信息查询不能声称保证免费。
<!-- DALTON_CAP_ELSE -->   - 友好文档大类：`researchdata.research(route="alphaengine", operation="list_filters", params={"filter_type": "categories"})`（无参 `list_filters()` 仅返回 `categories`，可直接用于 `params.document_categories`）；
   - 细粒度二级分类 `type_ids`：`researchdata.research(route="alphaengine", operation="list_filters", params={"filter_type": "document_types", "document_code": "summary"})`；
   - 行业词典（用于文档搜索 `industry_names`，`industry_ids` 仅用于录制任务，均不是 `type_ids`）：`researchdata.research(route="alphaengine", operation="list_filters", params={"filter_type": "industries"})`。
2. **按类别分次检索**：每次只查一个类别（外资深度报告 `foreign_report`、卖方研报与点评 `sell_side_report`/`sell_side_comment`、会议/调研纪要 `meeting_minutes`、本机构会议 `institution_meetings`、专家库 `expert_library` 分开检索，避免 `institution_meetings` 与非会议分类同用触发 `E_SCOPE_CONFLICT`），调用 `researchdata.research(route="alphaengine", operation="search_library", query=..., start=..., end=..., params={"document_categories": [...], "sort": "relevance"})`（或传 `type_ids`；时间范围通过顶层 `start` 与 `end` 传入，默认覆盖过去 12 个月；有关键词时 `sort` 必须为 `"relevance"`）。
3. **核心结论必须 `get_document` 读全文**：`search_library` 仅用于召回，严禁只看标题或 snippet 下结论。专家库或机构会议材料可先调用 `operation="get_document_info"` 查看文档类型、页数与已读状态，再挑出 6–10 篇代表性多空研报与纪要调用 `operation="get_document"`（`content_field` 仅接受 `"auto"|"original_text"|"content"|"digest"|"digest_cn"|"main_point"|"question_answer"`，按 `next_offset` 续读直到 `complete=true` 或 `next_offset` 为空）读取正文；注意基础信息查询不能声称保证免费。
<!-- /DALTON_CAP -->4. **逐篇结构化记录**：机构名称、署名分析师、发布日期、标题、`doc_id`、核心论点与关键假设、评级与目标价（如有）。<!-- DALTON_CAP_ELSE -->### B1. 公开卖方观点与会议纪要精读
1. **分主题检索公开卖方点评与机构观点**：使用 `web_search` 与 `web_fetch` 按评级变动、目标价调整、盈利预测修正与深度点评等主题检索过去 12 个月主流券商与外资行的公开观点。
2. **精读核心全文**：挑选 6–10 篇代表性多空点评、公开会议纪要或深度机构文章读取原文，严禁只看搜索摘要下结论。
3. **逐篇结构化记录**：机构名称、署名分析师（如有）、发布日期、标题与原始 URL、核心论点与关键假设、评级与目标价（如有）。<!-- /DALTON_CAP -->

### B2. 卖方一致预期地图与分歧点
<!-- DALTON_CAP:batch4_connectors -->- **一致预期基准**：结合 <!-- DALTON_CAP:estimates -->`dalton_estimates.consensus(ticker=T)`<!-- DALTON_CAP_ELSE -->`yf_analysis` / `fundamentals` 一致预期接口<!-- /DALTON_CAP --> 与卖方模型，列出未来两年（`0y`、`+1y`）营业收入、核心分部收入、营业利润率、EPS 及核心 KPI 的卖方一致预期中位数与高低区间，标明日期与分析师家数。
<!-- DALTON_CAP_ELSE -->- **一致预期基准**：结合 <!-- DALTON_CAP:researchdata_bridge -->`researchdata.finance(route="estimates", ticker=T)`<!-- DALTON_CAP_ELSE -->`yf_analysis` / `fundamentals` 一致预期接口<!-- /DALTON_CAP --> 与卖方模型，列出未来两年（`0y`、`+1y`）营业收入、核心分部收入、营业利润率、EPS 及核心 KPI 的卖方一致预期中位数与高低区间，标明日期与分析师家数。
<!-- /DALTON_CAP -->- **2–4 个核心分歧点**：找出卖方之间明确打架的 2–4 个关键变量，每个写清：乐观派（Bull）假设多少、依据是什么；悲观派（Bear）假设多少、依据是什么。
- **过去 12 个月评级与目标价变化路径**：梳理过去一年主要外资行/大行何时上调或下调了评级与目标价、从多少调到多少、当时的核心理由是什么。
- **最近一次集体预期修正的触发事件**：卖方最近一次普遍上修或下修盈利预测是由哪次财报、指引或行业事件触发的。

<!-- DALTON_CAP:company_wiki|sales_notes|tmtb|funda_ai -->### B3. <!-- DALTON_CAP:sales_notes|tmtb|funda_ai -->内部认知（跨库检索与公司 Wiki）<!-- DALTON_CAP_ELSE -->公司 Wiki 与既有认知<!-- /DALTON_CAP -->
- 调用<!-- DALTON_CAP:sales_notes|tmtb|funda_ai --> `dalton_research_all.search(query="...", params={"layer": "all"})`<!-- DALTON_CAP:company_wiki --> 及 <!-- /DALTON_CAP --><!-- /DALTON_CAP --><!-- DALTON_CAP:company_wiki -->`dalton_company_wiki`（只列公司目录用 `dalton_company_wiki.list(params={"company": TICKER})`；按主题/关键词检索用 `dalton_company_wiki.search(query="...", params={"company": TICKER})`——`search` 必须带 `query`；若返回 `status="partial"` 或 `warnings` 提示列表有更多文档，需缩小筛选范围或调高合法 `limit`，确保读取完整文档列表）<!-- /DALTON_CAP -->。
- 命中后调用<!-- DALTON_CAP:sales_notes|tmtb|funda_ai --> `dalton_research_all.read(document="...")` 或<!-- /DALTON_CAP -->对应连接器的 `read` 读取正文<!-- DALTON_CAP:sales_notes|tmtb -->（多票日报如 TMTB、sales-notes 按 `next_offset` 翻页摘取本公司段落）<!-- /DALTON_CAP -->。
- **合规与去重纪律**：<!-- DALTON_CAP:company_wiki -->
  - 公司 Wiki 里的专家访谈与管理层小范围交流已通过合规流程，照常使用，注明日期、专家身份（不写姓名）及后续验证情况；<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes|tmtb|funda_ai -->
  - FUNDA AI、TMTB、销售邮件若转述同一份卖方研报，只算一条来源链，不重复计票；<!-- /DALTON_CAP -->
  - 梳理过去一年对该公司的历史观点演进，作为判断“市场共识与我们自身认知如何变化”的锚点。<!-- DALTON_CAP_ELSE -->### B3. 工作区既有认知与历史观点演进
- 检索当前工作区知识层（`thesis.md`、`debate.md`、`verdicts.md` 与 `research/` 历史底稿）及相关同业工作区笔记，梳理过去一年对该公司的历史观点演进，作为判断“市场共识与我们自身认知如何变化”的锚点。
- **去重纪律**：多家媒体或卖方点评转述同一份研报或事件时，只算一条来源链，不重复计票。<!-- /DALTON_CAP -->

<!-- DALTON_CAP:guidepoint -->### B4. Guidepoint 专家访谈
- 调用 `dalton_guidepoint.search_library(query="<英文研究问题>", params={"keywords": ["<Company Name>", "<TICKER>"]})`（`query` 为 1–1000 字符的英文研究问题；`params.keywords` 放公司常用名与 ticker，1–10 个非空字符串，多项之间 OR、词组内部 AND，先筛访谈再按 `query` 排问答摘录；可按需加 `params.recency_bias=30` 偏好近期访谈；注意仅返回问答摘录、无全文接口、无 cursor 翻页）。
- **英文构造检索词**，围绕以下五个一线维度检索：
  1. 客户真实采用率、续费与流失原因（Adoption & Churn）；
  2. 竞争对手赢单/输单真实反馈（Win/Loss Dynamics）；
  3. 渠道库存、折扣返利与供应链信号（Channel & Supply Chain）；
  4. 前高管或资深从业者对公司组织执行力与文化的评价（Execution & Culture）；
  5. 真实定价权与合同条款结构（Pricing & Contract Terms）。
- 若无目标公司直接专家纪要，放宽至主要竞品或上下游行业视角重试一次，并在正文中标明“行业旁证”。
- **原文引用红线**：每处直接引用 **不超过 20 个英文词**，并紧跟专家身份、访谈日期与 transcript ID / `source_attribution`。<!-- DALTON_CAP_ELSE -->### B4. 产业链与一线从业者公开访谈
- 使用 `web_search` 与 `web_fetch` 检索行业播客、技术峰会访谈、垂直行业媒体深度报道与供应链/客户公开案例，围绕以下五个一线维度收集证据：
  1. 客户真实采用率、续费与流失原因（Adoption & Churn）；
  2. 竞争对手赢单/输单真实反馈（Win/Loss Dynamics）；
  3. 渠道库存、折扣返利与供应链信号（Channel & Supply Chain）；
  4. 前高管或资深从业者对公司组织执行力与文化的公开评价（Execution & Culture）；
  5. 真实定价权与合同条款结构（Pricing & Contract Terms）。
- 若无目标公司直接一线访谈，放宽至主要竞品或上下游行业视角检索，并在正文中标明“行业旁证”。
- **引用规范**：直接引用原话不超过 3 句，并紧跟受访者身份、发布日期与来源 URL。<!-- /DALTON_CAP -->

### B5. 卖方盲点（2–4 条）
- 提炼 **2–4 条对公司基本面或长期价值至关重要、但当前卖方研报普遍忽略或权重给错的盲点**（例如：会计折旧年限变更掩盖真实成本、SBC 长期摊薄、渠道塞货、或某项隐含资产/新业务未进入卖方分部估值），并解释为什么卖方没有充分讨论。

### B6. 逐题证据小结与缺口
- 按 `references/branch-common.md` 第四节格式，汇总 Q3、Q4、Q5、Q7、Q8、Q9、Q10、Q12 的支持证据、最强反证与未决缺口。

### B7. 引用与完成标记
- 在文末 `## 引用` 节按 `[引用1]`…`[引用N]` 顺序列出全部引用<!-- DALTON_CAP:alphaengine|guidepoint|company_wiki|sales_notes|tmtb|funda_ai -->（<!-- DALTON_CAP:alphaengine -->研报带 `doc_id`，<!-- /DALTON_CAP --><!-- DALTON_CAP:guidepoint -->专家访谈带 transcript ID 与身份，<!-- /DALTON_CAP --><!-- DALTON_CAP:company_wiki|sales_notes|tmtb|funda_ai -->研究库带 `document_id`，<!-- /DALTON_CAP -->公开材料写明来源与 URL，与正文一一对应）<!-- DALTON_CAP_ELSE -->（研报与公开访谈写明机构/身份、日期与原始 URL，与正文一一对应）<!-- /DALTON_CAP -->，末行写 `<!-- 完成 -->`。
