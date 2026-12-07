# 财报前瞻检索与取证规程（`retrieval.md`）

本文件定义 `dalton-earnings-preview`（PS.8）的证据记录字段、<!-- DALTON_CAP:alphaengine|sales_notes|tmtb|funda_ai|research_all -->已启用的内部研究库必查入口<!-- DALTON_CAP_ELSE -->多源公开检索入口<!-- /DALTON_CAP -->、分阶段检索策略、图片核对硬规则、一轮公开 X 检索边界与停止降级规则。

---

## 一、取证记录字段与覆盖日志

### 1. 证据笔记必留字段

边查边把已采用的原文短摘和上下文写入 `research/<D>-preview-<季度>/evidence-notes.md`。每条证据记录必须保留以下 12 项字段：
1. **来源入口**：<!-- DALTON_CAP:alphaengine|sales_notes|tmtb|funda_ai|research_all --><!-- DALTON_CAP:alphaengine -->`alphaengine` / <!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes -->`dalton_sales_notes` / <!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->`dalton_tmtb` / <!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->`dalton_funda_ai` / <!-- /DALTON_CAP --><!-- DALTON_CAP:!sales_notes,!tmtb,!funda_ai,research_all -->`dalton_research_all` / <!-- /DALTON_CAP -->`estimates` / `sec`<!-- DALTON_CAP_ELSE -->`dalton_sec` / `estimates` / `WebSearch`<!-- /DALTON_CAP -->（及公开社媒 `x_api.search_posts`<!-- DALTON_CAP:wechat_mp -->；可选补充 `dalton_wechat_mp`<!-- /DALTON_CAP -->）
2. **原始 ID / URL**：如 <!-- DALTON_CAP:alphaengine -->`doc_id`、<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes -->`mail:<ID>`、<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->`tmtb:<ID>`、<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->`funda:<ID>`、<!-- /DALTON_CAP --><!-- DALTON_CAP:wechat_mp -->`wxmp:<ID>`、<!-- /DALTON_CAP -->SEC accession 或原帖 URL
3. **文件标题**
4. **作者与真实身份**：区分买方原话、机构 sales 转述买方、机构 sales 个人观点、卖方分析师、独立研究作者<!-- DALTON_CAP:tmtb|funda_ai -->（FUNDA AI / TMTB）<!-- /DALTON_CAP -->、公司管理层
5. **发布日期与时间戳**（必须 `<= as-of` 冻结时刻）
6. **涉及财季与期间口径**（区分 FY / CY、单季 Q / 累计 YTD / MTD）
7. **正文定位**：页码、章节标题、表格名、图片 ID 或电话会段落
8. **原始来源链**：若为转述，写明上游原始报告或调研出处（同一上游只计 1 条独立证据）
9. **观点 / 数字类型**：`company_guide` / `street_consensus` / `broker_forecast` / `buyside_bogey` / `high_freq_data` / `debate_claim`
10. **单位与会计/业务口径**：币种、GAAP / Non-GAAP、固定汇率（CC）或分部口径
11. **支持的结论**
12. **已读正文 / 已核原图状态**：`full_text_read: true/false`、`image_verified: true/false/na`

> **硬约束**：只读了搜索摘要（snippet）而未 `read` / `get_document` 读正文的候选材料，**严禁进入最终事实清单与正文引用**。

### 2. 检索覆盖记录表

在报告末尾“来源与覆盖”章节逐项列出 <!-- DALTON_CAP:alphaengine|sales_notes|tmtb|funda_ai --><!-- DALTON_CAP:alphaengine -->**`AlphaEngine`**、<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes -->**`sales-notes`**、<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->**`TMTB`**、<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->**`FUNDA AI`**、<!-- /DALTON_CAP -->**`行业前瞻`、`X`** 各通道<!-- DALTON_CAP_ELSE -->**`SEC / 公司 IR`、`一致预期`、`公开卖方与行业前瞻`、`X`** 各通道<!-- /DALTON_CAP -->的覆盖状态<!-- DALTON_CAP:wechat_mp -->（按需补充检索公众号文章库时一并登记 `dalton_wechat_mp`，标为「按需」）<!-- /DALTON_CAP -->：
- 查询词与时间窗口（`start` 至 `end`）
- 实际精读篇数
- 命中的最新文档日期
- 通道状态：`找到有效证据` / `已查无相关结果` / `渠道失败（注明具体错误或额度状态）`

本地缓存无结果或日期陈旧时，不能把“缓存未命中”写成“源头无此信息”。

---
<!-- DALTON_CAP:batch4_connectors -->
<!-- DALTON_CAP:alphaengine|sales_notes|tmtb|funda_ai|research_all|estimates -->## 二、内部研究库入口与一致预期接口

<!-- DALTON_CAP:alphaengine -->在 PTC 沙箱中调用 `dalton_alphaengine`（卖方研报与纪要）<!-- /DALTON_CAP --><!-- DALTON_CAP:alphaengine,estimates -->及 `dalton_estimates`（一致预期）<!-- /DALTON_CAP --><!-- DALTON_CAP:!alphaengine,estimates -->在 PTC 沙箱中调用 `dalton_estimates`（一致预期）<!-- /DALTON_CAP --><!-- DALTON_CAP:alphaengine|estimates -->前，查看 `<mcp-servers>` 与 `.agents/tools/docs/<server>/` 确认工具参数<!-- /DALTON_CAP --><!-- DALTON_CAP:alphaengine,sales_notes|alphaengine,tmtb|alphaengine,funda_ai|alphaengine,research_all|estimates,sales_notes|estimates,tmtb|estimates,funda_ai|estimates,research_all -->；<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes|tmtb|funda_ai -->已启用的独立研究库直接调用各自连接器（<!-- DALTON_CAP:sales_notes -->`dalton_sales_notes`<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes,tmtb|sales_notes,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->`dalton_tmtb`<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->`dalton_funda_ai`<!-- /DALTON_CAP -->）<!-- /DALTON_CAP --><!-- DALTON_CAP:!sales_notes,!tmtb,!funda_ai,research_all -->仅启用跨库研究连接器时，直接调用 `dalton_research_all`<!-- /DALTON_CAP -->。

```python
<!-- DALTON_CAP:alphaengine --># AlphaEngine（卖方研报、专家纪要、行业前瞻）
dalton_alphaengine.search_library(
    query="<公司名或代码>",
    start="<起日 YYYY-MM-DD>",
    end="<止日 YYYY-MM-DD>",
    limit=20,
    params={"sort": "relevance"},
)
dalton_alphaengine.get_document(
    params={"doc_id": "<搜索返回的 doc_id>"},
)

<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes --># Sales Notes（机构销售台邮件与买方反馈）
dalton_sales_notes.search(
    query="<公司名或代码>",
    start="<起日 YYYY-MM-DD>",
    end="<止日 YYYY-MM-DD>",
    limit=20,
    params={"layer": "raw"},
)
dalton_sales_notes.read(
    document="<返回的 mail:ID>",
)

<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb --># TMTB（TMT Breakout 独立买方/科技评论）
dalton_tmtb.search(
    query="<公司名或代码>",
    start="<起日 YYYY-MM-DD>",
    end="<止日 YYYY-MM-DD>",
    limit=20,
)
dalton_tmtb.read(
    document="<返回的 tmtb:ID>",
)

<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai --># FUNDA AI（独立基本面研究与高频图表）
dalton_funda_ai.search(
    query="<公司名或代码>",
    start="<起日 YYYY-MM-DD>",
    end="<止日 YYYY-MM-DD>",
    limit=20,
)
dalton_funda_ai.read(
    document="<返回的 funda:ID>",
)

<!-- /DALTON_CAP --><!-- DALTON_CAP:wechat_mp --># 公众号文章库（按需补充检索）
dalton_wechat_mp.search(
    query="<公司名或代码>",
    start="<起日 YYYY-MM-DD>",
    end="<止日 YYYY-MM-DD>",
    limit=20,
)
dalton_wechat_mp.read(
    document="<返回的 wxmp:ID>",
)

<!-- /DALTON_CAP --><!-- DALTON_CAP:!sales_notes,!tmtb,!funda_ai,research_all --># 跨库研究检索（仅启用跨库研究连接器时使用）
dalton_research_all.search(
    query="<公司名或代码>",
    ticker="<TICKER>",
    start="<起日 YYYY-MM-DD>",
    end="<止日 YYYY-MM-DD>",
    limit=20,
)
dalton_research_all.read(
    document="<返回的带前缀文档 ID>",
)

<!-- /DALTON_CAP --><!-- DALTON_CAP:estimates --># 一致预期与历史财报反应快照（必须落盘到 data/consensus/）
dalton_estimates.consensus(ticker="<TICKER>")
<!-- /DALTON_CAP -->```

### 各入口使用要点

- **公司名与 Ticker 双查**：已启用的<!-- DALTON_CAP:wechat_mp -->原有<!-- /DALTON_CAP -->研究入口均须用“公司名（含常用中英文别名）”与“Ticker”分别检索，避免漏召回<!-- DALTON_CAP:wechat_mp -->；公众号文章库（`dalton_wechat_mp`）按需补充<!-- /DALTON_CAP -->。<!-- DALTON_CAP:alphaengine -->
- **AlphaEngine**：有关键词检索时保持 `sort="relevance"`（无关键词浏览时默认 `sort="newest"`），时间范围放在 `start/end`；需要按来源过滤（`source_names`/`source_ids`）时先调 `dalton_alphaengine.list_filters(filter_type="sources", params={"query": ...})` 核实合法机构名，按行业过滤（文档搜索用 `industry_names`，录制任务才用 `industry_ids`）时先调 `dalton_alphaengine.list_filters(filter_type="industries")`，按二级分类过滤（`type_ids`）时调 `dalton_alphaengine.list_filters(filter_type="document_types", params={"document_code": ...})`（注意无参 `list_filters()` 仅返回友好 `categories`，切勿将其当作来源或行业词典）。注意 `Sector Specialist Commentary`、`TECH SKETCH`、`Special Situations Daily` 等销售台评论可能归在研报分类下，必须读正文核对作者属于 sales/trading 还是 research analyst。<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes -->
- **Sales Notes**：默认查原始邮件（排除 TMTB）；`layer="digest"` 仅作定位索引，引用前必须用 `dalton_sales_notes.read` 回读原始邮件 `mail:<ID>` 核实上下文与说话人身份。<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->
- **TMTB**：本地库代表已入库覆盖<!-- DALTON_CAP:alphaengine -->；若需补充最新几天的 TMTB，可在 AlphaEngine 中指定 `source_names: ["TMT Breakout"]` 补查，相同文档与本地缓存去重，不重复计票<!-- /DALTON_CAP -->。非 TMT 行业公司若无覆盖如实标注即可，不强凑材料。<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->
- **FUNDA AI**：属于独立研究来源，观点署名 `FUNDA AI`，**不自动计为卖方一致预期、直接买方证言或公司一手披露**；若与其他卖方或独立研究引用同一份上游数据/研报，只算 **1 条来源链**。原邮件若仅含节选或通知，不得声称已读网页全文。<!-- /DALTON_CAP --><!-- DALTON_CAP:wechat_mp -->
- **公众号文章库（`dalton_wechat_mp`，按需补充）**：在原有来源之外作为可选来源补充检索，引用与来源口径见 `.agents/skills/dalton-conventions/references/evidence-and-sources.md`。<!-- /DALTON_CAP --><!-- DALTON_CAP:research_all -->
- **跨库检索辅助**：`dalton_research_all.search(query=..., params={"sources": [...]})` 可用于补充交叉召回；**各已启用入口仍须分别检索并核对覆盖**。<!-- /DALTON_CAP --><!-- DALTON_CAP_ELSE -->## 二、公开研究与一致预期检索入口

1. **监管披露与公司 IR（`dalton_sec` / `WebSearch`）**：美股使用 `dalton_sec.list_filings` 与 `dalton_sec.get_company_facts` 读取上季财报与最新指引原文；港股与 A 股使用 `WebSearch` 查披露易（`site:hkexnews.hk`）、巨潮资讯及公司 IR 官网。
2. **卖方一致预期与历史财报反应（`estimates`）**：使用公开行情与一致预期工具（如 `yf_fundamentals`、`get_earnings_history`）获取一致预期快照并落盘到 `data/consensus/`。
3. **卖方前瞻、行业前瞻与高频跟踪（`WebSearch` / `web_fetch`）**：按“公司名（含常用中英文别名）”与“Ticker”分别检索主流卖方前瞻摘要、行业前瞻、公开电话会纪要及高频行业跟踪数据，优先回溯原始正文核实。<!-- DALTON_CAP:wechat_mp -->
4. **公众号文章库（`dalton_wechat_mp`，按需补充）**：可调用 `dalton_wechat_mp.search` / `dalton_wechat_mp.read` 补充检索，引用与来源口径见 `.agents/skills/dalton-conventions/references/evidence-and-sources.md`。<!-- /DALTON_CAP --><!-- /DALTON_CAP -->

---

## 三、分阶段检索策略

1. **阶段 1（预期门槛与高频 Color）**：
   - 先对公司名和 ticker 做宽检索，再根据已读线索挑选针对性词拆开补查：
     - 英文：`bogey`、`whisper`、`buy-side expectations`、`hurdle`、`into the print`、`channel checks`、`weekly tracking`；
     - 中文：`买方预期`、`业绩门槛`、`排产`、`出货`、`动销`、`流量`、`价格`。
   - 每次查询只带少量关键词，避免把十几个词塞进同一个 query 导致召回退化。
2. **阶段 2（个股与行业 Preview）**：
   - 查 `<公司名/Ticker> + earnings preview / 业绩前瞻`；
   - 另查 `<行业/板块名> + earnings preview / 季度前瞻`（**不强制标题含公司名**）。拿到行业前瞻报告后，在正文、跨公司比较表与附图中搜索目标公司名称、业务别名与 ticker。优先采用最新日期版本，旧版仅用于观察预期上修/下修轨迹。
3. **阶段 3（Debate 机制补查）**：
   - 复用阶段 1–2 已读证据，按因果机制归并多空分歧；仅当某个关键驱动变量缺乏正反方证据时，围绕该具体变量做一次定向补查，不无限循环重扫。

---

## 四、图片与全文核对硬规则

<!-- DALTON_CAP:alphaengine|sales_notes|tmtb|funda_ai -->1. **图片与图表原图核验**：
   - <!-- DALTON_CAP:sales_notes|tmtb|funda_ai -->当前独立研究连接器（<!-- DALTON_CAP:sales_notes -->`dalton_sales_notes`<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes,tmtb|sales_notes,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->`dalton_tmtb`<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->`dalton_funda_ai`<!-- /DALTON_CAP -->）仅返回文本检索结果与正文内容；<!-- /DALTON_CAP -->若关键表格位于公司演示稿 PDF、SEC 附件、公开网页图表或工作区本地图片中，必须打开对应原图逐项核对正负号、小数点、单位（百万/十亿/bps/%）与期间标签（FY/CY、Q/YTD）；
   - **所有来自自动识图描述或二手摘要的数字，必须回原图核验后方可作为数字证据**；若原图不可得、模糊或附件缺失，须如实标注缺口。
2. **正文完整分页读取与 `content_field` 字段选择**：
   - 正文 `read` / `get_document` 遇到截断或 `next_offset` 时，必须继续分页读取直至 `complete=true` 或 `next_offset` 为空（`get_document` 返回 `metadata.doc_id`、`complete`、`next_offset`，无顶层 `doc_id` 与 `has_more`）；仅看到标题或搜索摘要出现公司名，绝不等于已读过该机构的观点。<!-- DALTON_CAP:alphaengine -->
   - AlphaEngine `get_document` 支持 `params={"doc_id": ..., "content_field": "auto"|"original_text"|"content"|"digest"|"digest_cn"|"main_point"|"question_answer", "offset": 0, "max_chars": 30000}` 按字段独立分页读取（`doc_id` 保留完整字符串含 `_inst_` 后缀；映射：摘要 → `digest`/`digest_cn`，要点 → `main_point`，问答 → `question_answer`，原文/转录 → `original_text`）：当所选字段为空并返回 `warning` 与 `available_content_fields`（字段→字符数映射）时，改传有字符数的合法 `content_field`（如 `original_text`、`digest` 或 `question_answer`）；同一分页序列必须固定同一 `content_field` 按 `next_offset` 续读直到 `complete=true` 或 `next_offset` 为空，并核对 `content_sha256` 一致。<!-- /DALTON_CAP --><!-- DALTON_CAP_ELSE -->1. **图表与附表原图核验**：
   - **所有来自图片、PDF 演示稿或图表中的数字，必须查看原图逐项核对：正负号、小数点、单位（百万/十亿/bps/%）、期间标签（FY/CY、Q/YTD）**；
   - **严禁直接采信未经核对的自动识图文字描述作为数字证据**；若原图模糊或附件缺失，必须标注缺口，不得盲信二手摘要数字。
2. **正文完整读取**：
   - 使用 `web_fetch` 或文件读取工具读完目标报告与公告原文，仅看到标题或搜索摘要出现公司名，绝不等于已读过该机构的观点。<!-- /DALTON_CAP -->

---

## 五、一轮公开 X 检索：找 Narrative 共性，不做情绪投票

1. **调用方式与时间窗**：
   - 使用公开 X 检索工具（`x_api.search_posts`），设置 `from_date`（近 90 天起点）与 `to_date`（严格等于 `as-of` 冻结日期），按需开启图片理解。
   - **历史回测防泄漏**：必须逐条复核帖子实际发布时间戳，严格剔除 `as-of` 之后发布的帖子。
2. **保密与合规边界**：
   - 公开 X 查询词只允许包含公开公司名、ticker、行业术语与公开业务问题；**严禁将内部 sales 邮件原文、私有 buyside bogey 数字或未公开研报段落放入公共搜索框**。
3. **“一轮”的边界与去重规则**：
   - “一轮”指围绕公司财报预期与核心多空因果链做一次集中检索（必要时对遗漏机制加 1–2 条定向查询），不扩展 Reddit、雪球或员工匿名社区。
   - 按原帖 URL / status ID 去重，并核查其是否只是转述同一份卖方研报<!-- DALTON_CAP:tmtb -->、TMTB <!-- /DALTON_CAP -->或新闻：若多位 X 作者引用同一份卖方调查，只能表述为“该调查在公开讨论中被广泛传播”，**只能算 1 条原始证据链**。
   - 不凭账号头像或语气把普通发帖人认定为“机构买方”（核实不了背景的一律写“X 作者”）；纯喊单、纯技术图形点位、无业务因果机制的目标价一律剔除。

---

## 六、停止与降级规则

- 完成<!-- DALTON_CAP:alphaengine|sales_notes|tmtb|funda_ai -->已启用的内部研究入口分别检索<!-- DALTON_CAP_ELSE -->核心公开渠道分别检索<!-- /DALTON_CAP -->、行业前瞻排查与一轮公开 X 后，即以已核实的证据成稿。
- 若存在明确缺口，仅围绕该缺口用可用备用路径补查一次；遇到工具报错、凭证失效或配额告警时，如实记录到“来源与覆盖”章节（区分“无相关结果”与“渠道失败”；表格只登记状态，影响判断的缺口在正文相关判断处说明一次，表格不再重复写影响），不绕过权限、不编造替代数字。
<!-- DALTON_CAP_ELSE -->
<!-- DALTON_CAP:alphaengine|sales_notes|tmtb|funda_ai|research_all -->## 二、内部研究库入口与一致预期接口

<!-- DALTON_CAP:alphaengine -->在 PTC 沙箱中调用 `researchdata`（AlphaEngine 与一致预期）前，本线程先调一次 `researchdata.catalog()`<!-- /DALTON_CAP --><!-- DALTON_CAP:alphaengine,sales_notes|alphaengine,tmtb|alphaengine,funda_ai|alphaengine,research_all -->；<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes|tmtb|funda_ai -->已启用的独立研究库直接调用各自连接器（<!-- DALTON_CAP:sales_notes -->`dalton_sales_notes`<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes,tmtb|sales_notes,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->`dalton_tmtb`<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->`dalton_funda_ai`<!-- /DALTON_CAP -->）<!-- /DALTON_CAP --><!-- DALTON_CAP:!sales_notes,!tmtb,!funda_ai,research_all -->仅启用跨库研究连接器时，直接调用 `dalton_research_all`<!-- /DALTON_CAP -->。

```python
<!-- DALTON_CAP:alphaengine --># AlphaEngine（卖方研报、专家纪要、行业前瞻）
researchdata.research(
    route="alphaengine",
    operation="search_library",
    query="<公司名或代码>",
    start="<起日 YYYY-MM-DD>",
    end="<止日 YYYY-MM-DD>",
    limit=20,
    params={"sort": "relevance"},
)
researchdata.research(
    route="alphaengine",
    operation="get_document",
    params={"doc_id": "<搜索返回的 doc_id>"},
)

<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes --># Sales Notes（机构销售台邮件与买方反馈）
dalton_sales_notes.search(
    query="<公司名或代码>",
    start="<起日 YYYY-MM-DD>",
    end="<止日 YYYY-MM-DD>",
    limit=20,
    params={"layer": "raw"},
)
dalton_sales_notes.read(
    document="<返回的 mail:ID>",
)

<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb --># TMTB（TMT Breakout 独立买方/科技评论）
dalton_tmtb.search(
    query="<公司名或代码>",
    start="<起日 YYYY-MM-DD>",
    end="<止日 YYYY-MM-DD>",
    limit=20,
)
dalton_tmtb.read(
    document="<返回的 tmtb:ID>",
)

<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai --># FUNDA AI（独立基本面研究与高频图表）
dalton_funda_ai.search(
    query="<公司名或代码>",
    start="<起日 YYYY-MM-DD>",
    end="<止日 YYYY-MM-DD>",
    limit=20,
)
dalton_funda_ai.read(
    document="<返回的 funda:ID>",
)

<!-- /DALTON_CAP --><!-- DALTON_CAP:wechat_mp --># 公众号文章库（按需补充检索）
dalton_wechat_mp.search(
    query="<公司名或代码>",
    start="<起日 YYYY-MM-DD>",
    end="<止日 YYYY-MM-DD>",
    limit=20,
)
dalton_wechat_mp.read(
    document="<返回的 wxmp:ID>",
)

<!-- /DALTON_CAP --><!-- DALTON_CAP:!sales_notes,!tmtb,!funda_ai,research_all --># 跨库研究检索（仅启用跨库研究连接器时使用）
dalton_research_all.search(
    query="<公司名或代码>",
    ticker="<TICKER>",
    start="<起日 YYYY-MM-DD>",
    end="<止日 YYYY-MM-DD>",
    limit=20,
)
dalton_research_all.read(
    document="<返回的带前缀文档 ID>",
)

<!-- /DALTON_CAP --><!-- DALTON_CAP:researchdata_bridge --># 一致预期与历史财报反应快照（必须落盘到 data/consensus/）
researchdata.finance(route="estimates", ticker="<TICKER>")
<!-- /DALTON_CAP -->```

### 各入口使用要点

- **公司名与 Ticker 双查**：已启用的<!-- DALTON_CAP:wechat_mp -->原有<!-- /DALTON_CAP -->研究入口均须用“公司名（含常用中英文别名）”与“Ticker”分别检索，避免漏召回<!-- DALTON_CAP:wechat_mp -->；公众号文章库（`dalton_wechat_mp`）按需补充<!-- /DALTON_CAP -->。<!-- DALTON_CAP:alphaengine -->
- **AlphaEngine**：有关键词检索时保持 `sort="relevance"`（无关键词浏览时默认 `sort="newest"`），时间范围放在 `start/end`；需要按来源过滤（`source_names`/`source_ids`）时先调 `researchdata.research(route="alphaengine", operation="list_filters", params={"filter_type": "sources", "query": ...})` 核实合法机构名，按行业过滤（文档搜索用 `industry_names`，录制任务才用 `industry_ids`）时先调 `operation="list_filters", params={"filter_type": "industries"}`，按二级分类过滤（`type_ids`）时调 `operation="list_filters", params={"filter_type": "document_types", "document_code": ...}`（注意无参 `list_filters()` 仅返回友好 `categories`，切勿将其当作来源或行业词典）。注意 `Sector Specialist Commentary`、`TECH SKETCH`、`Special Situations Daily` 等销售台评论可能归在研报分类下，必须读正文核对作者属于 sales/trading 还是 research analyst。<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes -->
- **Sales Notes**：默认查原始邮件（排除 TMTB）；`layer="digest"` 仅作定位索引，引用前必须用 `dalton_sales_notes.read` 回读原始邮件 `mail:<ID>` 核实上下文与说话人身份。<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->
- **TMTB**：本地库代表已入库覆盖<!-- DALTON_CAP:alphaengine -->；若需补充最新几天的 TMTB，可在 AlphaEngine 中指定 `source_names: ["TMT Breakout"]` 补查，相同文档与本地缓存去重，不重复计票<!-- /DALTON_CAP -->。非 TMT 行业公司若无覆盖如实标注即可，不强凑材料。<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->
- **FUNDA AI**：属于独立研究来源，观点署名 `FUNDA AI`，**不自动计为卖方一致预期、直接买方证言或公司一手披露**；若与其他卖方或独立研究引用同一份上游数据/研报，只算 **1 条来源链**。原邮件若仅含节选或通知，不得声称已读网页全文。<!-- /DALTON_CAP --><!-- DALTON_CAP:wechat_mp -->
- **公众号文章库（`dalton_wechat_mp`，按需补充）**：在原有来源之外作为可选来源补充检索，引用与来源口径见 `.agents/skills/dalton-conventions/references/evidence-and-sources.md`。<!-- /DALTON_CAP --><!-- DALTON_CAP:research_all -->
- **跨库检索辅助**：`dalton_research_all.search(query=..., params={"sources": [...]})` 可用于补充交叉召回；**各已启用入口仍须分别检索并核对覆盖**。<!-- /DALTON_CAP --><!-- DALTON_CAP_ELSE -->## 二、公开研究与一致预期检索入口

1. **监管披露与公司 IR（`dalton_sec` / `WebSearch`）**：美股使用 `dalton_sec.list_filings` 与 `dalton_sec.get_company_facts` 读取上季财报与最新指引原文；港股与 A 股使用 `WebSearch` 查披露易（`site:hkexnews.hk`）、巨潮资讯及公司 IR 官网。
2. **卖方一致预期与历史财报反应（`estimates`）**：使用公开行情与一致预期工具（如 `yf_fundamentals`、`get_earnings_history`）获取一致预期快照并落盘到 `data/consensus/`。
3. **卖方前瞻、行业前瞻与高频跟踪（`WebSearch` / `web_fetch`）**：按“公司名（含常用中英文别名）”与“Ticker”分别检索主流卖方前瞻摘要、行业前瞻、公开电话会纪要及高频行业跟踪数据，优先回溯原始正文核实。<!-- DALTON_CAP:wechat_mp -->
4. **公众号文章库（`dalton_wechat_mp`，按需补充）**：可调用 `dalton_wechat_mp.search` / `dalton_wechat_mp.read` 补充检索，引用与来源口径见 `.agents/skills/dalton-conventions/references/evidence-and-sources.md`。<!-- /DALTON_CAP --><!-- /DALTON_CAP -->

---

## 三、分阶段检索策略

1. **阶段 1（预期门槛与高频 Color）**：
   - 先对公司名和 ticker 做宽检索，再根据已读线索挑选针对性词拆开补查：
     - 英文：`bogey`、`whisper`、`buy-side expectations`、`hurdle`、`into the print`、`channel checks`、`weekly tracking`；
     - 中文：`买方预期`、`业绩门槛`、`排产`、`出货`、`动销`、`流量`、`价格`。
   - 每次查询只带少量关键词，避免把十几个词塞进同一个 query 导致召回退化。
2. **阶段 2（个股与行业 Preview）**：
   - 查 `<公司名/Ticker> + earnings preview / 业绩前瞻`；
   - 另查 `<行业/板块名> + earnings preview / 季度前瞻`（**不强制标题含公司名**）。拿到行业前瞻报告后，在正文、跨公司比较表与附图中搜索目标公司名称、业务别名与 ticker。优先采用最新日期版本，旧版仅用于观察预期上修/下修轨迹。
3. **阶段 3（Debate 机制补查）**：
   - 复用阶段 1–2 已读证据，按因果机制归并多空分歧；仅当某个关键驱动变量缺乏正反方证据时，围绕该具体变量做一次定向补查，不无限循环重扫。

---

## 四、图片与全文核对硬规则

<!-- DALTON_CAP:alphaengine|sales_notes|tmtb|funda_ai -->1. **图片与图表原图核验**：
   - <!-- DALTON_CAP:sales_notes|tmtb|funda_ai -->当前独立研究连接器（<!-- DALTON_CAP:sales_notes -->`dalton_sales_notes`<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes,tmtb|sales_notes,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->`dalton_tmtb`<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->`dalton_funda_ai`<!-- /DALTON_CAP -->）仅返回文本检索结果与正文内容；<!-- /DALTON_CAP -->若关键表格位于公司演示稿 PDF、SEC 附件、公开网页图表或工作区本地图片中，必须打开对应原图逐项核对正负号、小数点、单位（百万/十亿/bps/%）与期间标签（FY/CY、Q/YTD）；
   - **所有来自自动识图描述或二手摘要的数字，必须回原图核验后方可作为数字证据**；若原图不可得、模糊或附件缺失，须如实标注缺口。
2. **正文完整分页读取与 `content_field` 字段选择**：
   - 正文 `read` / `get_document` 遇到截断或 `next_offset` 时，必须继续分页读取直至 `complete=true` 或 `next_offset` 为空（`get_document` 返回 `metadata.doc_id`、`complete`、`next_offset`，无顶层 `doc_id` 与 `has_more`）；仅看到标题或搜索摘要出现公司名，绝不等于已读过该机构的观点。<!-- DALTON_CAP:alphaengine -->
   - AlphaEngine `get_document` 支持 `params={"doc_id": ..., "content_field": "auto"|"original_text"|"content"|"digest"|"digest_cn"|"main_point"|"question_answer", "offset": 0, "max_chars": 30000}` 按字段独立分页读取（`doc_id` 保留完整字符串含 `_inst_` 后缀；映射：摘要 → `digest`/`digest_cn`，要点 → `main_point`，问答 → `question_answer`，原文/转录 → `original_text`）：当所选字段为空并返回 `warning` 与 `available_content_fields`（字段→字符数映射）时，改传有字符数的合法 `content_field`（如 `original_text`、`digest` 或 `question_answer`）；同一分页序列必须固定同一 `content_field` 按 `next_offset` 续读直到 `complete=true` 或 `next_offset` 为空，并核对 `content_sha256` 一致。<!-- /DALTON_CAP --><!-- DALTON_CAP_ELSE -->1. **图表与附表原图核验**：
   - **所有来自图片、PDF 演示稿或图表中的数字，必须查看原图逐项核对：正负号、小数点、单位（百万/十亿/bps/%）、期间标签（FY/CY、Q/YTD）**；
   - **严禁直接采信未经核对的自动识图文字描述作为数字证据**；若原图模糊或附件缺失，必须标注缺口，不得盲信二手摘要数字。
2. **正文完整读取**：
   - 使用 `web_fetch` 或文件读取工具读完目标报告与公告原文，仅看到标题或搜索摘要出现公司名，绝不等于已读过该机构的观点。<!-- /DALTON_CAP -->

---

## 五、一轮公开 X 检索：找 Narrative 共性，不做情绪投票

1. **调用方式与时间窗**：
   - 使用公开 X 检索工具（`x_api.search_posts`），设置 `from_date`（近 90 天起点）与 `to_date`（严格等于 `as-of` 冻结日期），按需开启图片理解。
   - **历史回测防泄漏**：必须逐条复核帖子实际发布时间戳，严格剔除 `as-of` 之后发布的帖子。
2. **保密与合规边界**：
   - 公开 X 查询词只允许包含公开公司名、ticker、行业术语与公开业务问题；**严禁将内部 sales 邮件原文、私有 buyside bogey 数字或未公开研报段落放入公共搜索框**。
3. **“一轮”的边界与去重规则**：
   - “一轮”指围绕公司财报预期与核心多空因果链做一次集中检索（必要时对遗漏机制加 1–2 条定向查询），不扩展 Reddit、雪球或员工匿名社区。
   - 按原帖 URL / status ID 去重，并核查其是否只是转述同一份卖方研报<!-- DALTON_CAP:tmtb -->、TMTB <!-- /DALTON_CAP -->或新闻：若多位 X 作者引用同一份卖方调查，只能表述为“该调查在公开讨论中被广泛传播”，**只能算 1 条原始证据链**。
   - 不凭账号头像或语气把普通发帖人认定为“机构买方”（核实不了背景的一律写“X 作者”）；纯喊单、纯技术图形点位、无业务因果机制的目标价一律剔除。

---

## 六、停止与降级规则

- 完成<!-- DALTON_CAP:alphaengine|sales_notes|tmtb|funda_ai -->已启用的内部研究入口分别检索<!-- DALTON_CAP_ELSE -->核心公开渠道分别检索<!-- /DALTON_CAP -->、行业前瞻排查与一轮公开 X 后，即以已核实的证据成稿。
- 若存在明确缺口，仅围绕该缺口用可用备用路径补查一次；遇到工具报错、凭证失效或配额告警时，如实记录到“来源与覆盖”章节（区分“无相关结果”与“渠道失败”；表格只登记状态，影响判断的缺口在正文相关判断处说明一次，表格不再重复写影响），不绕过权限、不编造替代数字。
<!-- /DALTON_CAP -->