# 数字核验 check_draft 改为“模型先判断”设计方案

## 核心结论

草稿数字核验工具 `check_draft`（`src/dalton/tools/publish_tools.py:149` → `src/dalton/publish/service.py:961`）在报告定稿前抽出草稿数字并对照来源生成核验清单，只给智能体参考、保持发布畅通（`src/dalton/publish/service.py:976`）。生产 45 天数据中，单稿中位含 677 个数字，37.5% 被打上标记，但抽样 180 条里真正有用的仅约 3%（6 条），其余多是对错表格行列、弄混期间口径，或因跑满 30 分钟超时而悬空。本线前三轮用正则表达式修补口径规则（第二轮变动 4,402 行过拟合，第三轮缩至新增 1,333 行），仍留下跨公司串数、跨期引文、凑比率过关等 8 条漏报路径。根本原因是自然语言里的“同主体、同指标、同期间”变化无穷，靠代码规则枚举总会漏。

本方案改为**“模型先判断语义，代码后做机械复核”**：
1. **职责切分清楚**：合并原有的两轮大语言模型（`LLM`，下称模型）调用为一轮。代码只管抽数字位置、宽召回候选来源、在模型指出的原文上验字面和算术；主体、指标、期间、升降方向、是否属于作者假设全交模型读上下文判断。
2. **结论收敛为四种**：事实数字只输出**已核实、冲突、来源里没有、无法判断**；报告顶部只列“冲突”与“真缺来源”，最多 20 条。
3. **更快且代码减半**：同批共用去重来源池，按词元（`token`，模型读写与计费的长度单位）预算分批、8 路并发，中位稿冷启动目标 **≤ 60 秒**，改稿增量 **≤ 20 秒**；核心三文件总行数预计从现状 **8,773 行**（主分支 **8,137 行**）减至约 **4,450 行**。

---

## 1. 代码与模型的分工

**结论**：模型一次读懂自然语言口径并指出原文出处，代码只做确定性的提取、召回与数学验算；彻底移除正则口径裁决层。

现行五阶段串行流程（抽取 → 步骤 B 前置预匹配 `Pre-B` → 步骤 B `Step B` 模型打标 → 步骤 C `Step C` 正则匹配 → 步骤 D `Step D` 模型补判，`src/dalton/publish/audit.py:1749-2120`）简化为**四步单轮流水线**：

| 步骤 | 执行方 | 核心动作 |
|---|---|---|
| **① 抽数字与位置** | 代码（`numbers.py`） | 从轻量标记文本（`Markdown`）正文与表格抽出数字、区间端点、单位与字面显式正负号，记录所在句、章节标题、表格行头与列头及 `[引用N]` 映射。 |
| **② 宽召回候选段落** | 代码（`match.py`） | 汇集显式引用目标与按关键词、同义词、期间词召回的来源段落；同批共用一份去重来源池，按真实请求词元预算分批。 |
| **③ 语义判断与举证** | 模型（`audit.py`） | 结合段落与表头判断同主体、同指标口径、同期间、升降方向及是否作者假设，并给出单个来源的逐字引文位置（推算项给出公式与各操作数引文）。 |
| **④ 原文与算术复核** | 代码（`audit.py` + `match.py`） | 核对引文与数字确实逐字出现在该来源原文、单位换算后数值相等（或确认冲突不等）、推算公式算出来成立。 |

**四步细节与对现存 8 类漏洞的根治**：
- **抽取只跳明确结构格式**：仅跳过代码块、超文本标记语言（`HTML`）注释、引用编号、带上下文日期时间、单独财期标签（如 `3Q26`〔2026 财年第三季度〕）、证券代码与美国证监会（`SEC`）申报附件号（如年报 `10-K`、新闻稿附件 `EX-99.1`）（`src/dalton/publish/numbers.py:62-84`）。保留裸整数与带单位四位整数（修 `src/dalton/publish/numbers.py:1747, 2069` 漏抽“出货 8 台”“单店收入 2024 元”）；删掉前置词猜负号与正则豁免标签（修 `src/dalton/publish/numbers.py:134, 241, 1635`）。同时确定性检查引用键是否存在、电子表格（`.xlsx` / `Excel`）是否已重算。
- **召回宁多勿漏、正文只发一份**：优先纳入 `[引用N]` 指向的事实台账（`facts.md`）、论点证据（`thesis.json`）、模型单元格与出处记录（`provenance`）；读取 `.xlsx` 时一并提取单元格所在行头、列头与表级单位说明（修 `src/dalton/publish/service.py:290-291` 与 `src/dalton/publish/match.py:2445` 因指标期间留空而放过错格的问题）。再用同义词表（`DEFAULT_METRIC_ALIASES`，`src/dalton/publish/match.py:25`）宽召回候选段落。同批共用去重来源池，每个数字只传来源标识列表，移除固定前 8 条截断与正文重复拼接（修 `src/dalton/publish/match.py:3133, 3291` 与 `src/dalton/publish/audit.py:980, 997` 单批膨胀至 43 万字符的问题）。
- **语义口径一律交模型**：模型同时读取章节导语、完整句子与表头，判定：① **同主体与分部**（区分美团与京东、集团总营收与云分部、本方预测与券商目标价，修 `src/dalton/publish/match.py:836, 928`）；② **同指标与会计口径**（区分通用会计准则 `GAAP`、非通用会计准则 `Non-GAAP`、国际财务报告准则 `IFRS`、实际值与管理层指引）；③ **同期间**（含“去年同期”等相对期间）；④ **升降方向**（如“同比下降 15%”记方向 `-1`，修 `src/dalton/publish/numbers.py:1635`）；⑤ **推算与假设边界**（推算须确认操作数语义上构成目标指标且候选池中无同口径直接冲突，修 `src/dalton/publish/match.py:859, 1658` 与 `src/dalton/publish/audit.py:883`；带假设标签但同时引用了模型单元格或外部来源的数字，照常核对该来源是否冲突，修 `src/dalton/publish/numbers.py:134, 2107`）。
- **复核只验字面与算术**：代码核对模型返回的来源标识与逐字引文 `quote`（原文摘录）存在于候选池、字面数字 `quote_number_raw` 存在于 `quote` 中，再按 `UNIT_BASE`（`src/dalton/publish/match.py:54-84`）换算单位（含 `.xlsx` 百分比小数 `×100`、基点 `bp`〔万分之一〕换算、区间逐端点比对）。删掉复核里的正则口径否决与增速旁路 `growth_ok`（修 `src/dalton/publish/audit.py:827, 841, 847`）；同量纲下的十倍抄录错直接判为冲突（修 `src/dalton/publish/match.py:592` 与 `src/dalton/publish/audit.py:906`）。

---

## 2. 四种核验结论与报告呈现

**结论**：事实核验统一归入四种结论；报告顶部只放最多 20 条“冲突”与“真缺来源”，让智能体一眼看清要改哪几处。

1. **已核实（`verified`）**：模型给出同口径来源的逐字引文位置（或推算公式及各操作数引文位置），且代码完成原文存在性、单位换算与算术等式复核。若模型报冲突但代码换算单位后数值相等（如 `8.45 亿元` 对 `845 百万元`），直接归为已核实。
2. **冲突（`contradicted`）**：模型确认同主体、同指标口径、同期间而数值不符，给出逐字引文，且代码复核确认原文存在、量纲兼容且换算后超出容差（含十倍、百倍抄录错）。报告附上草稿原句、来源标识与原文摘录。
3. **来源里没有（`unverified`）**：客观事实需要外部依据，按结构化子因（`src/dalton/publish/match.py:182`）细分为：① **真缺来源**（无引用且候选来源池中均未找到）；② **所引来源未记载该项**（来源可读但模型确认无该口径数据）；③ **引用失效**（引用表缺失、键名缺失、模型未重算等，报告按失效键合并成 1 条展示，`src/dalton/publish/audit.py:2425`）。
4. **无法判断（`uncertain`）**：单批或总时限超时、模型调用异常、模型拿不准，或模型返回的引文与公式未通过代码机械复核（修 `src/dalton/publish/audit.py:904` 冲突引文定位失败被改写成“来源里没有”的问题）。

模型识别出的纯作者判断与情景假设（如加权平均资本成本 `WACC` 假设、目标估值倍数、行动阈值）在确认与所引模型单元格无冲突后，连同结构性附带计数归入结果对象 `AuditResult` 的“不需核实”（`exempt`〔豁免〕/ `incidental`〔附带项〕，`src/dalton/publish/audit.py:295-305, 664`），保持工具一行摘要与下游字段完全兼容（`src/dalton/tools/publish_tools.py:149-173`）。

**报告顶部呈现（`drafts/<slug>.audit.md`，`<slug>` 为草稿简称）**：首段列出四类计数与失效引用合并提示；紧随其后的**高置信问题表**只列“冲突”与“真缺来源”，按“冲突优先 → 摘要与结论章 → 估值、目标价与内部收益率（`IRR`）章 → 其他章节”排序，上限 20 条（`src/dalton/publish/audit.py:136-145, 658-661, 2434-2451`）。

---

## 3. 批量并发、增量缓存与耗时估算

**结论**：按相邻段落每批 30–50 个数字与真实请求词元双控打包、8 路并发；缓存键覆盖上文期间说明，且将一切失败与超时拦在缓存之外，冷启动控制在 1 分钟内。

- **分批与并发**：未命中缓存的相邻段落与表格按顺序打包，每批 **30–50 个数字**（`audit_judge_batch_size`，`src/dalton/dalton.yaml:127`），同时按**实际序列化后的结构化数据交换格式（`JSON`）体积**限制单批输入 ≤ 20,000 词元（约 5–6 万字符，修 `src/dalton/publish/audit.py:1715` 估算与发送不一致的问题）。保持 `audit_concurrency = 8` 并发（`src/dalton/dalton.yaml:126`）；单批超时由 300 秒收紧至 **90 秒**，单批超时且距总上限 `audit_total_timeout_s = 1800` 秒（`src/dalton/dalton.yaml:128`）仍有余量时，自动折半拆成两小批并发重试 1 次（`src/dalton/publish/audit.py:1037-1042`）。
- **增量缓存键（只重核改动段落）**：段落缓存 `<slug>.audit.cache.json` 采用带密钥哈希消息认证码（`HMAC`）与安全哈希摘要算法（`SHA-256`）签名（`src/dalton/publish/audit.py:1594-1620`）。每个段落（或含表注与表头的整张表格）的缓存键包含五部分：
  1. 本段落或整张表格原文；
  2. **上文期间与口径上下文**：多级章节标题链 + **本节内前序段落中含财期（如 `FY2025`〔2025 财年〕）、币种或口径声明的引导句**（修 `src/dalton/publish/numbers.py:2364` 与 `src/dalton/publish/audit.py:1665` 改上文期间后下段仍复用旧结论的漏洞）；
  3. 本段引用的 `[引用N]` 号码与解析目标列表；
  4. 所涉来源内容的 `SHA-256` 哈希（无脚注段落绑定全工作区 `sources_sha256`，`src/dalton/publish/audit.py:416`）；
  5. 核验模型与提示词版本指纹（`src/dalton/publish/audit.py:455`）。
- **失败与超时零缓存**：段落缓存（`src/dalton/publish/audit.py:1623`）和 `.audit.md` 整稿缓存（修 `src/dalton/publish/audit.py:2557` 与 `src/dalton/publish/service.py:1074` 复用模型调用错误 `llm_error` 的漏洞）只收录确定结论；凡含 `uncertain` 或未完成标记 `incomplete_reason`（超时、截止、模型报错、漏回、复核失败）的条目，均跳过写盘与整稿复用，留待下轮自动重核。
- **总时长估算与目标**（默认模型 `gemini-4-neon-medium-oauth`，经开放授权 `OAuth` 通道调用，`src/dalton/dalton.yaml:118`）：
  - 本地抽取 + 轻量索引召回 + 机械复核：合计 **< 3 秒**；
  - **中位稿（~680 个数字）冷启动**：约 16–18 批，8 并发分 2–3 波，每波 12–18 秒，预计 **30–50 秒**（目标 **≤ 60 秒**）；
  - **千数级深度稿（~1,050 个数字）冷启动**：约 26 批分 4 波，预计 **55–90 秒**（目标 **≤ 120 秒**）；
  - **改稿增量重核（改动 1–5 段）**：1 波并发，预计 **10–20 秒**（完全未改稿命中整稿缓存 **< 1 秒**）。

---

## 4. 现有代码保留与删除清单

**结论**：删掉第一轮独立打标管线、全套口径正则裁决器与自动凑推算逻辑，核心三文件总行数从现状 **8,773 行**（主分支 `origin/base-145` 为 **8,137 行**）降至约 **4,450 行**，`src/dalton/publish/service.py:283-301` 仅增补约 30 行读取 `.xlsx` 行列标题。

| 文件 | 主分支行数 | 本线现状行数 | 改后预计行数 | 净变化（较现状） |
|---|---:|---:|---:|---:|
| `src/dalton/publish/numbers.py` | 2,662 | 2,862 | ~1,550 | -1,312 行 |
| `src/dalton/publish/match.py` | 3,121 | 3,293 | ~1,350 | -1,943 行 |
| `src/dalton/publish/audit.py` | 2,354 | 2,618 | ~1,550 | -1,068 行 |
| **合计** | **8,137** | **8,773** | **~4,450** | **-4,323 行（-49%）** |

- **`numbers.py`**：
  - **保留**：`ExtractedFigure`（`numbers.py:388`）、显式结构掩码 `_mask_excluded_spans`（`numbers.py:62-84, 1507`）、供召回对齐的 `normalize_period`（`numbers.py:429`）、单位量级解析 `_determine_unit_and_scale`（`numbers.py:547`）、脚注与引用表解析 `parse_footnotes` / `_resolve_footnote_bundle`（`numbers.py:764-891, 1425`）、台账解析 `parse_facts_ledger`（`numbers.py:1050-1264`）、数字与区间抽取 `extract_figures`（`numbers.py:1597-2157`）、段落分块 `compute_paragraph_blocks`（`numbers.py:2346`，升级缓存键）。
  - **删除**：整套 Step B 独立模型打标管线 `FigureLabelItem`–`FigureLabels`、`_incidental_guard_reject_reasons`、`_split_markdown_sections_and_chunks`、`label_figures_with_status`（`numbers.py:28-41, 298-384, 2160-2331, 2418-2859`）；正则豁免 `_exempt_reason_for_span` 与句级 `[阈值]`（`numbers.py:106-144`）；前置词猜负号 `_STRONG_NEG_PREFIX_RE`（`numbers.py:241, 1635`）；正则切指标 `_extract_metric_from_context`（`numbers.py:652-755`）；裸整数 `<10` 与带单位四位整数跳过分支（`numbers.py:1747, 1937, 2060, 2069`）。
- **`match.py`**：
  - **保留**：`UNIT_BASE`（`match.py:54`）、`MatchCandidate` / `MatchOutcome`（`match.py:147-184`）、自引用与旧论点识别（`match.py:187-273`）、单位换算与容差 `_to_base` / `_are_dimensions_compatible` / `values_within_tolerance`（`match.py:459-602`）、`SourceParseCache`（`match.py:620`）、推算纯算术验算 `verify_derived_formula`（`match.py:851-885`）、`.xlsx` 可扩展标记语言（`XML`）读取与重算检查 `read_model_cell` / `count_unrecalculated_formulas` / `_merge_model_cells_with_models_doc`（`match.py:1005-1632, 1824-1963`）、从 `match_figures`（`match.py:2013-2745`）抽出的引用键存在性检查、宽口径候选召回 `retrieve_candidate_sources`（`match.py:25, 1749, 3009`）。
  - **删除**：全套口径与分部正则 `_GROWTH_WORDS`–`_CN_SEGMENT_NOUN_RE`、`_extract_accounting_basis`、`_extract_caliber`、`_specific_text_metric_group`、写死公司分部表 `_BUILTIN_KNOWN_SEGMENTS`、`_same_text_metric`、`metrics_same_caliber`、`_effective_text_metric`（`match.py:86-144, 648-840, 888-897`）；推算里的正则口径门槛（`match.py:858-864`）；同量纲十倍差标量纲不符（`match.py:592-597`）；正文确定性匹配 `_inspect_text_source` 及 ≥10 万裸整数判等捷径（`match.py:900-1002`）；本方模型格硬限制 `_RequiresModelCellOnly`（`match.py:1644`）；自动凑比率 `apply_derived_figure_matching`（`match.py:1658-1746`）；`match_figures` 确定性数值裁决与无脚注全表重扫主体（`match.py:1966-3006`）。
- **`audit.py`**：
  - **保留**：`AuditResult` 与四桶摘要 `format_audit_summary_from_dict`（`audit.py:242-413, 584-745`）、输入哈希与配置指纹（`audit.py:416-577`）、机械引文定位与复核 `_find_candidate_source` / `_extract_quote_numbers` / `verify_llm_judge_verdict`（`audit.py:751-788, 863-922`）、批量判断 `judge_figures_batch_with_llm` 与预算分批 `_split_judge_batches_by_budget`（`audit.py:941-1083, 1707`）、段落与整稿签名缓存（`audit.py:180-239, 1594-1704, 2487-2590`）、主入口 `aaudit_draft`（`audit.py:1728`）、报告与批注渲染 `render_audit_md` / `render_annotated_draft`（`audit.py:2337-2484, 2593`）。
  - **删除**：引文子句切分、正则口径二次否决与 `growth_ok` 旁路 `_periods_in_text`–`_anchor_quote_claim`（`audit.py:791-855`）；Pre-B 预匹配与多阶段子进程胶水 `_has_relative_period_shift`–`_deadline_marked_outcomes`（`audit.py:1334-1586, 1838-1959`）；收尾二次调用自动推算 `_finalize_outcomes_task`（`audit.py:2156-2157`）及 `F-xxx,F-xxx` 缓存特例（`audit.py:1590, 1661`）；按提示文案子串反推状态的旧分支（`audit.py:114-115, 130-131`）。

---

## 5. 验收方案

**结论**：用三地市场盲测完整实稿同时考核“顶部标记有用率 ≥ 50%、植入错召回 ≥ 90% 且零误核实、冷启动 ≤ 60 秒”。

1. **盲测样本（隔离编写过程）**：由团队负责人（`lead`）提供未参与代码与提示词编写的**港股、A 股、美股完整研究稿件各 1 份**（含配套 `thesis.json`、`facts.md`、`.xlsx` 模型与 `provenance` 记录，覆盖港元、人民币、美元及中英文财报原文）。
2. **原稿精度与冷启动耗时**：
   - **有用标记占比 ≥ 50%**：人工盲审三份原稿报告顶部列出的全部问题项（每份上限 20 条），真实冲突与真实缺来源条数占顶部展示条数的比例 ≥ 50%（对比生产基线 3%）；
   - **耗时达标**：清空缓存冷启动，中位规模稿件 **≤ 60 秒**、千数级深度稿 **≤ 120 秒**，超时未判数为 **0**；改单段复跑 **≤ 20 秒**，改上文期间说明后下段准确触发重核。
3. **已知错误注入召回**：在三份稿件中各植入 **5 类共 10 处已知错误（共 30 处）**——① **期间错误**（拿上年数写当年）；② **方向错误**（`-15%` 写成增长 15%，或 `+15%` 写成下降 15%）；③ **数量级错误**（同单位十倍抄错，或百万误作十亿）；④ **公式错误**（无关两数凑出相同百分比，或增速算错）；⑤ **跨主体/跨口径错误**（京东数写美团、指引当实际、带 `[假设]` 却引用冲突的 `.xlsx` 单元格）。要求：**30 处错误被误判为“已核实”的条数为 0**，作为“冲突”检出的召回率 **≥ 90%**。

---

## 6. 待用户决定（3 项）

1. **核验模型档位**：
   - **推荐**：继续采用现行 `gemini-4-neon-medium-oauth`（回退链保留 `gpt-6.2-sol-oauth`、`claude-opus-5-5-oauth`，`src/dalton/dalton.yaml:118-124`）。去掉重复正文与首轮打标后输入干净，中等档位兼顾 60 秒速度目标与成本；若三份盲测稿召回达标即定型，低于 90% 再单独升档。
   - 备选：直接切换至审稿级高推理模型（如 `gemini-4-argon-high-oauth` 或 `gpt-6.2-sol-oauth`），推理余量更足，冷启动约 90–150 秒。
2. **正文中省略 `[引用N]` 的复述事实（如摘要段复述后文已引用的核心数字）**：
   - **推荐**：允许模型从工作区已有台账与证据中宽召回核实，原文对上且机械复核通过即判“已核实”，确无出处才报“真缺来源”，省去智能体在摘要每句话机械补脚注。
   - 备选：凡客观事实缺少 `[引用N]` 一律标“来源里没有”，要求句句挂脚注。
3. **报告正式发布工具 `publish_report`（`src/dalton/publish/service.py:1931, 1985`）的联动边界**：
   - **推荐**：与 `check_draft` 共用同一套模型先判断逻辑与签名缓存（定稿前核过且未改稿则 1 秒复用）；维持现有门禁口径，仅“冲突”与客观事实“来源里没有”退回修改，“无法判断”随审批卡交投资经理（`PM`，Portfolio Manager）拍板。
   - 备选：`publish_report` 仅在出现“冲突”或“引用失效”时退回，其余“来源里没有”作为提示随附独立审稿与投资经理审批卡。

## 7. 用户决定（2026-12-01）
1. 核验模型沿用 `gemini-4-neon-medium-oauth`（回退链不变）；盲测召回低于 90% 再升档。
2. 未挂 `[引用N]` 的复述事实：从工作区已有台账与证据宽召回核实，原文对上且机械复核通过即"已核实"，确无出处才报"真缺来源"。
3. `publish_report` 与 `check_draft` 共用同一套判断与签名缓存；"冲突"与客观事实"来源里没有"退回修改，"无法判断"随审批卡交 PM。
