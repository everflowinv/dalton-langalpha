---
name: dalton-earnings-preview
description: "产出财报前瞻报告与可对账的结构化预测清单：厘清五类预期门槛（含买方 bogey）与高频数据、EPS 质量与指引隐含门槛、核心分歧及三情景反应框架。公司临近发榜、用户想明确预期门槛与看点时使用；需多源检索，几分钟内可完成。"
command: dalton-earnings-preview
depends_on_skills: [dalton-conventions, dalton-model]
supersedes_upstream: [earnings-preview]
---

# Dalton 财报前瞻（`dalton-earnings-preview`）

Fund methodology: .agents/skills/dalton-conventions/SKILL.md — read before the first deliverable.
公司认知按 `.agents/skills/dalton-knowledge/SKILL.md` 的读序读（`agent.md` 托管块 → `thesis.md` → `debate.md` → 按需 `drivers.md`、`management.md`、`verdicts.md`、`agenda.md`）；收尾按 `.agents/skills/dalton-agenda/SKILL.md` 的三步。

---

## 目标

在公司财报发布前三个交易日（由 `dalton-earnings-calendar` 建立的 `tm3` 自动任务触发，或由分析师手动触发），依次回答三个核心问题：
1. **投资者真正的预期门槛（bar / bogey）是多少，高频数据指向什么方向？**
2. **本次财报对当季业绩与下季/全年指引看什么，EPS 质量与管理层指引隐含门槛在哪？**
3. **当前多空核心分歧（debate）共享哪些前提与因果机制，本次财报能验证什么？**

并将本次要验证的判断用 `scripts/predictions.py` 写成结构化 `predictions.json`，供财报发布后快讯（`dalton-earnings-flash`）与次日深度链（`dalton-earnings-deep`）逐条对账。

---

## 8 步执行流程

### Step 1：锁定标的与时点（冻结时钟 Freeze the Clock）

1. **确认基础身份与四期期间映射**：公司名称、股票代码（ticker）、业务别名、目标财季（严格区分 `FY` 与 `CY`，沿用公司自身财季命名如 `FY26Q3`），并固定四期标签供全篇表格共用：**本季、上季、去年同期、两年前同期**（季节性强的指标在同比旁并列两年叠加增速）。
2. **冻结研究截止时间（`as-of`）**：
   - 实时前瞻：取自动任务触发时刻（或当前会话开始时刻）为唯一 `as-of`；
   - 历史回测前瞻：严格以指定的历史截止时点（如财报发布前 3 天）为 `as-of`，**所有检索必须显式带上截止日期（`end` / `to_date` / `end_date`），截止时间之后的信息一律禁止使用**。
3. **确认发布日期与窗口**：
   - 从 `../Home/dalton/earnings-calendar.json` 或 `agenda.watch.events` 读取官方发布日期、BMO/AMC 及官方来源链接；未经官方确认的写“未确认”，绝不自行编造。
   - **检索时间窗**：预期材料取近 **30 天**（材料不足时可扩展至上一次财报后）；核心 debate 取近 **90 天**。
4. **基线快照**：
   - 读取工作区 `thesis.md`、`debate.md`、`drivers.md`、`management.md`；
   - 取公司上一季财报给出的最新官方指引作为比较基线；
   - 看本方模型：实时前瞻运行 `python3 .agents/skills/dalton-model/scripts/model_status.py --workspace-dir . --latest-disclosed <最新已披露季度>`（财报前即上一季），按 `.agents/skills/dalton-model/SKILL.md`「运行开头看模型是否落后」安排，再用当前版本作本方基线；历史回测前瞻跳过这个脚本，直接读 `data/models.json` 里 `as-of` 截止时间之前登记的最后一个版本作本方基线。本方数字与一致预期分开写来源。
<!-- DALTON_CAP:batch4_connectors -->   - <!-- DALTON_CAP:estimates -->调用 `dalton_estimates.consensus(ticker=T)` 获取一致预期快照<!-- DALTON_CAP_ELSE -->通过公开市场数据与一致预期工具（如 Yahoo Finance 与公开行情接口）获取一致预期快照<!-- /DALTON_CAP -->，并按 P0-D.6 规范落盘到 `data/consensus/<YYYY-MM-DD_HHMM>.json`；同步通过流通股与空头数据工具拉取财报前流通股与空头持仓数据，写明目标财季、数据公开时点与检索时点并冻结写入 `research/<D>-preview-<季度>/positioning.json`（供财报后深度点评归因持仓拥挤度；历史回测仅采信 `as-of` 前已公开的版本，拿不到合格历史快照时如实记为缺口，不写入事后数据）。
<!-- DALTON_CAP_ELSE -->   - <!-- DALTON_CAP:researchdata_bridge -->调用 `researchdata.finance(route="estimates", ticker=T)` 获取一致预期快照<!-- DALTON_CAP_ELSE -->通过公开市场数据与一致预期工具（如 Yahoo Finance 与公开行情接口）获取一致预期快照<!-- /DALTON_CAP -->，并按 P0-D.6 规范落盘到 `data/consensus/<YYYY-MM-DD_HHMM>.json`；同步通过流通股与空头数据工具拉取财报前流通股与空头持仓数据，写明目标财季、数据公开时点与检索时点并冻结写入 `research/<D>-preview-<季度>/positioning.json`（供财报后深度点评归因持仓拥挤度；历史回测仅采信 `as-of` 前已公开的版本，拿不到合格历史快照时如实记为缺口，不写入事后数据）。
<!-- /DALTON_CAP -->
### Step 2：优先级 1 —— Buyside Bogey 与高频数字 Color（投入最大检索精力）

按 [`references/retrieval.md`](references/retrieval.md) <!-- DALTON_CAP:alphaengine|sales_notes|tmtb|funda_ai -->必须分别检索已启用的内部研究库入口（<!-- DALTON_CAP:alphaengine -->**AlphaEngine**<!-- /DALTON_CAP --><!-- DALTON_CAP:alphaengine,sales_notes|alphaengine,tmtb|alphaengine,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes -->**sales-notes**<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes,tmtb|sales_notes,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->**TMTB**<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->**FUNDA AI**<!-- /DALTON_CAP -->；每个入口按公司名和 ticker 分别查）<!-- DALTON_CAP_ELSE -->通过 `WebSearch`、工作区历史笔记及公开市场/研究渠道，按公司名和 ticker 分别检索财报前瞻、一致预期修正与高频跟踪数据<!-- /DALTON_CAP -->：

<!-- DALTON_CAP:wechat_mp -->- **公众号文章库（`dalton_wechat_mp`，按需补充）**：可按公司名与股票代码补充检索，引用与来源口径见 `.agents/skills/dalton-conventions/references/evidence-and-sources.md`。
<!-- /DALTON_CAP -->- **检索关键词**：`bogey`、`whisper`、`hurdle`、`investor expectations`、`into the print`、`买方预期`、`业绩门槛`、`渠道跟踪`，以及与该公司业务直接相关的高频指标（`sell-through`、`bookings`、`shipments`、`traffic`、`价格`、`排产`）。
- **真实门槛五分（严禁混同；完整细则见 `.agents/skills/dalton-conventions/references/evidence-and-sources.md` §5）**：区分公司指引、卖方一致预期（`street_estimate`）、具名机构预测、明确的买方门槛（Buyside Bogey / Whisper）与本稿判断五类身份；**只有来源明确引用投资者调研或买方预期时才可标为 buyside bogey**；sales 本人的预测不是买方共识；sales 转述必须写“某机构 sales 转述买方预期”；“大家都想看 beat”只作定性描述，不补造数字；若四处均未查到有来源的买方数字门槛，必须明确写“**本轮未找到有来源的买方数字门槛**”。
- **数字与高频数据记录规范**：
  - 每个数字必须记录：`指标、期间、币种/单位、GAAP/non-GAAP 或业务口径、原始日期、说话人、原文短摘`。
  - 每个高频数据必须记录：`最新值、较上次变化、样本覆盖、传导到收入还是利润、为什么对这次财报重要`。
  - **禁止不当对比与重要性旗标**：不直接比较不同天数的 MTD 窗口、毛额（Gross）与净额（Net）、累计（YTD）与单季（Q）。数字冲突时先对齐期间与口径；确属不同观点的真分歧并排列出，**绝不取简单平均充当“市场共识”**。遇到三类情形显式标为重要预期差：指引、一致预期与买方门槛差距宽于行业常态；关键指标偏离过去四季趋势斜率；增速放缓或利润率压缩超过预设阈值。

### Step 3：优先级 2 —— 业绩看法与关注点

复用已读材料并补查**单公司前瞻、行业/板块前瞻（不要求标题含公司名，进正文/表格/附图查公司与别名）<!-- DALTON_CAP:sales_notes|tmtb|funda_ai -->、sales 邮件、TMTB、FUNDA AI<!-- DALTON_CAP_ELSE -->及公开机构评论<!-- /DALTON_CAP -->**：<!-- DALTON_CAP:wechat_mp -->可按需补充检索公众号文章库（`dalton_wechat_mp`），引用与来源口径见 `.agents/skills/dalton-conventions/references/evidence-and-sources.md`。<!-- /DALTON_CAP -->

- **拆分短期与中期门槛**：严格区分“本季业绩 beat 不 beat”与“下季/全年指引及长期叙事的门槛”。
- **区分市场焦点与本稿重点**：分别写清“市场最关注什么”和“本稿认为最决定预期差的变量是什么”，不把本稿判断伪装成市场共识。
- **提问口径隔离**：写作前先读 `.agents/skills/dalton-conventions/references/evidence-and-sources.md` §6 并按其执行，标注电话会或研报中未经管理层确认的分析师提问数字。
- **同业/上下游先发财报与宏观传导（Read-through）**：同业、客户、供应商近期先发财报或重要宏观数据发布，仅在能指明具体业务传导机制时列入，标明传导路径、置信度及**是否已反映在一致预期中**（已入预期者不构成预期差）。

### Step 4：EPS 质量与指引隐含门槛桥（Guidance Bridge）

1. **EPS 质量观察表**：排查一次性项目、有效税率、稀释股本（回购节奏、可转债稀释）、利息与投资公允价值变动、外汇折算、重组/诉讼费用等会扭曲表面 EPS 的项目，输出五列表：
   `| 项目 | 为什么扭曲 | 财报前风险 | 财报后怎么判断 | 影响模型哪一行 |`
   并明确说明卖方一致预期口径是否与公司实际核心经营口径一致。
2. **指引隐含门槛（Guidance Bridge）**：
   - 调用 `get_earnings_history`（或 `estimates` 快照中的近 8 期记录）统计过去 8 个季度收入与核心利润指标相对于自身指引及一致预期的 beat 频率与中位幅度；
   - 读取工作区 `management.md` 中关于管理层指引保守程度的历史记录，判断保守程度是稳定、扩大还是收窄；
   - 推导出本次“**指引隐含的真实门槛**”（注明样本季度数及管理层/指引政策是否发生过变化）。

### Step 5：优先级 3 —— 核心 Debate 与 Narrative 共性 + 一轮 X

1. **先合并内部观点，再补一轮公开 X**：
   - 先将内部四入口中的同义观点去重归并，再按 [`references/retrieval.md`](references/retrieval.md) 调用 `x_api.search_posts` 做一轮公开主题检索（时间窗 90 天且截至 `as-of`；严禁把内部邮件或私有 bogey 数字放进公开查询）。
2. **按因果机制聚类（禁止按表面关键词合并）**：
   - 沿着“**共同前提 → 因果机制 → 关键变量 → 对盈利/估值的含义**”聚类。例如两位作者都谈订单，一个讲需求加速、一个讲供给受限，必须分成两条机制，不能因为都出现“订单”而合并。
3. **独立性与来源链去重**：称为“共享 narrative（叙事）”至少需要 **≥2 个独立原始来源**支持；同源转述去重、单源标注与热度辨别，写作前先读 `.agents/skills/dalton-conventions/references/evidence-and-sources.md` §3、§4 并按其执行。
4. **可观察验证点、电话会必听问题与事前冻结（`frozen_pre_event=true`）**：
   - 每个核心 debate 必须绑定一个**本次财报可观察的验证点**（及管理层电话会最需关注的 3–4 个核心问题：为什么重要、什么回答证实、什么回答证伪、需要警惕的回避措辞）；近期重大新闻争议中可随本次财报或指引直接检验的量化预测写入 `predictions.json`（财报后由 `reconcile.py` 逐条对账），其余定性或跨季跟踪问题在前瞻收尾登记到 `agenda`（`next_validations` / `open_questions`）并记下验证项 ID，由财报后深度点评按 ID 只结案本次确实可验证的条目（跨季或本季无法验证的保持未结案并更新下次验证日期）；
   - 只能长期验证、本季财报无法证伪的条件单独列出；
   - 对照工作区 `debate.md`，写明本轮分歧与知识层现有 debate 的对应关系，并在收尾（Step 8 第 5 项）将本次财报前的预期门槛写入 `debate` 的 `debates[].expectations[]` 数组中 `frozen_pre_event=true` 的事前冻结条目（含 `metric`、`period`、`unit`、`street`/`buyside`/`house` 各带 `value`、`basis`、`as_of`、`sources`，以及 `event_id`、官方财报发布时刻 `t0`、严格早于 `t0` 的三个时间戳 `published_at`、`acquired_at`、`frozen_at` 与 `reconstructed: false`；完整样例见 `.agents/skills/dalton-knowledge/references/structured-write-example.md`），防止财报后用事后评论倒推事前 bogey。

### Step 6：情景与反应框架

1. **Bull / Base / Bear 三情景表**：以“真实预期门槛（bar）”为基准（而非去年同期），列出三情景下的：`收入｜EPS/核心利润｜关键驱动｜管理层会怎么说（Management tell）｜证伪点｜可能的股价反应`，并指出哪类弱业绩可买（weak print buyable）、哪类强业绩易冲高回落（strong print fadeable）。
2. **历史财报反应**：列出过去 4–8 次财报相对于门槛的结果、次日（T+1）涨跌幅、**后续（T+5 与 T+20 交易日）延续还是反转**及驱动原因（当前股价定价锚统一写在报告开头的核心门槛句，不重复展开）。
3. **期权隐含波动与交易面**：
   - 调用 `get_options_chain`（筛选跨过财报日的最近到期日与平值附近行权价，分别取 `call` 和 `put`）与 `get_options_snapshot`；取价时优先采用最新买卖报价的中价，若报价带盘口过期标记则不当作最新成交；报告里注明工具返回的报价时效说明；
   - 计算平值跨式组合中价除以现价（`straddle mid / spot`），必须写明**到期日与剩余期限**；
   - 若最近期权到期日远晚于财报日，不放入标题数字，重标为“到期期限波动率背景（expiry-tenor volatility context）”，说明其包含非财报时间价值；结合 Step 1 冻结的流通股与空头数据（空头占流通股比例、回补天数）给出财报前交易面拥挤度。

### Step 7：生成结构化预测（`predictions.json`）

调用 `scripts/predictions.py` 生成并校验 `research/<D>-preview-<季度>/predictions.json`：

```bash
python3 .agents/skills/dalton-earnings-preview/scripts/predictions.py write \
  --file research/<D>-preview-<季度>/predictions.json \
  --input <准备好的预测 JSON 文件或通过 --stdin 传入>

python3 .agents/skills/dalton-earnings-preview/scripts/predictions.py validate \
  --file research/<D>-preview-<季度>/predictions.json --strict
```

- **11 个必填字段**：`id, metric, period, basis, our_expectation, street, bogey, why, verify_how, linked_debate, linked_pillar`。
- **最低覆盖硬门槛**：
  1. 营业收入（Revenue）；
  2. EPS（或公司最核心的利润指标，如 Adjusted Operating Income / EBITDA）；
  3. 下季或全年指引（Guidance）；
  4. 2–4 个关键业务运营 KPI（按 `.agents/skills/dalton-earnings-flash/references/kpi-packs.md` 选取，未披露的重要 KPI 列为数据需求）；
  5. 第三节中的每个核心 debate 至少对应一条可验证预测。

### Step 8：成稿、自检与收尾三步

1. **成稿落盘**：写作前先读 `.agents/skills/dalton-conventions/references/writing.md` §4、§6 并按其执行，按 [`templates/preview.md`](templates/preview.md) 将中文前瞻写到 `drafts/<D>-preview-<季度>.md`；开头用 3 句以内直接给出核心判断（真实门槛、关键预期差、最需验证的判断）。
2. **第 1 轮语言审查**：成稿后先调用 `check_language(draft_path="drafts/<D>-preview-<季度>.md", round=1)`（只标问题），读 `drafts/<D>-preview-<季度>.md.language.md` 清单并逐条修改草稿（只改语言表达，不动事实、数字、术语、引用编号与判断强度；完整细则见 `.agents/skills/dalton-language/SKILL.md`）。工具报错不算通过：重试或如实汇报未完成，不得跳过。
3. **交付前自检清单**：
   - [ ] <!-- DALTON_CAP:alphaengine|sales_notes|tmtb|funda_ai -->已启用的内部研究入口（<!-- DALTON_CAP:alphaengine -->AlphaEngine<!-- /DALTON_CAP --><!-- DALTON_CAP:alphaengine,sales_notes|alphaengine,tmtb|alphaengine,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes -->sales-notes<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes,tmtb|sales_notes,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->TMTB<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->FUNDA AI<!-- /DALTON_CAP -->）及行业前瞻<!-- DALTON_CAP_ELSE -->公开研究渠道、工作区笔记与行业前瞻<!-- /DALTON_CAP -->均已按公司名和 ticker 检索；
   - [ ] 关键引用均已读过正文全文（未仅凭搜索摘要引用）；
   - [ ] 图片表格中的数字已回原图核对正负号、小数点、单位和期间（所有来自自动识图描述的数字均已回原图核验）；
   - [ ] 真实门槛五分清晰，buyside bogey 有明确来源或写明“本轮未找到有来源的买方数字门槛”；
   - [ ] 信息身份、期间、口径完整保留，同源转述已去重不重复计票；
   - [ ] 历史回测模式下确认零未来信息泄漏（所有来源日期 `<= as_of`）；
   - [ ] “本轮未取得”与“渠道/工具失败”分开写明；
   - [ ] `predictions.py validate --strict` 通过，正文第五节“核对清单”与 `predictions.json` 一一对应；
   - [ ] 末尾按 `.agents/skills/dalton-conventions/references/writing.md` §6 附 `## 引用` 表，每个 `[引用N]` 都能在表里找到对应核验来源。
4. **第 2 轮语言审查（终稿）**：自检与内容修订全部完成后、调用 `check_draft` 之前，调用 `check_language(round=2)` 并按清单完成终稿语言修改（只改语言表达，不动事实、数字、术语、引用编号与判断强度）；草稿有改动就再调用一次 `check_language(round=2)` 对终稿复核（记录追加在同一 `<草稿>.language.json`），使最后一条第 2 轮记录绑定终稿哈希。本次产出中其他给人读的 .md 笔记（research/ 检索与对账笔记等）同样各审两轮：第 1 轮审完按清单改，第 2 轮复核，改过就再跑一次 round=2 确认；json/xlsx 等机器文件、bg_data/、data/、lenses_work/、model_dump/、知识层渲染文件与 .audit/.annotated/.language 附属文件免审（完整细则见 `.agents/skills/dalton-language/SKILL.md`）。
5. **知识层写入与 `dalton-agenda` 收尾三步**：
   - 调用 `knowledge_update(doc="drivers", ...)` 追加本轮取得的高频指标最新读数；
   - **在 T−3 将预期门槛写入 `debate` 的事前冻结条目**：调用 `knowledge_update(doc="debate", ...)` 标注本次财报可检验的 debate，并在对应分歧的 `debates[].expectations[]` 中将财报前锁定的预期门槛写为 `frozen_pre_event: true` 条目——带齐 `metric`、`period`、`unit`、`street`/`buyside`/`house`（非空一侧必填 `value`、`basis`、`as_of`、`sources`）、`event_id`（如 `"META_FY26Q3_EARNINGS"`）、官方财报发布时刻 `t0`（ISO 8601 时间戳）、**三个均严格早于 `t0`（`< t0`）的时间戳** `published_at`（预期来源发布时间）、`acquired_at`（我方检索获取时间）、`frozen_at`（本次前瞻冻结时间，即 `as-of`）以及 `reconstructed: false`（样例见 `.agents/skills/dalton-knowledge/references/structured-write-example.md`）。若工作区的 `thesis` 已是 v2（含 `underwriting`），可同步更新 `thesis.market_view.observations`（每项含 `claim`、`who`、`as_of`、`sources`、`confidence`）；**若工作区的 `thesis` 还是 v1（没有 `underwriting`），收尾不要往 `thesis` 里单独加 `market_view.observations`**（一旦写入任何 v2 字段，整份 `thesis` 就会按 v2 校验并要求同时补齐 `underwriting` 与 `house_view` 的全部 v2 字段）；
   - 调用 `knowledge_append_verdict` 记录事件五词结论（`trigger.kind="earnings"`，`trigger.ref` 填 `<dalton_wake>` 的 `tm3` 信号 id 或 `"manual"`；通常为 `NO_CHANGE`，若前瞻研究已改变判断则如实填写），并在同次调用的 `agenda_ops` 中加入“财报发布当天对照 `debate` 中 `frozen_pre_event=true` 冻结门槛与 `research/<D>-preview-<季度>/predictions.json` 逐条核对”的验证项，同时把 Step 5 梳理出的定性/跨季跟踪问题登记为带明确 ID 与目标日期的 `next_validations` / `open_questions`（供后续深度点评按 ID 仅结案当季可验证条目）；
   - 调用 `check_draft(draft_path="drafts/<D>-preview-<季度>.md")` 生成数字核验反馈；PM 要求正式发布时调用 `publish_report(draft_path="drafts/<D>-preview-<季度>.md", title="<公司名>（<TICKER>）<季度> 财报前瞻", kind="earnings_preview", slug="<ticker-lower>-preview-<季度小写>-<D>")`；
   - **推送稿两轮语言审查与原样回复**：写作前先读 `.agents/skills/dalton-conventions/SKILL.md` §8 并按其执行（个人推送卡片写作要求与用词对照表，其中 `## 结论` 用一两句话说清即将发布什么、市场关注的核心焦点及对我们看法的影响），将推送正文写入 `research/push/<D>-earnings-preview-<季度>.md`，完成两轮 `check_language` 后以该文件全文逐字作为最后回复（外部通知由 Dalton 通知模块按用户的<!-- DALTON_CAP:channel_feishu -->飞书<!-- DALTON_CAP_ELSE -->通知<!-- /DALTON_CAP -->开关统一处理）。

### 收尾门禁：汇报完成前必须过完成契约（`dalton_check_done`）

- 第 5 项全部做完后、向 PM 汇报“完成”前，必须调用 `dalton_check_done(workflow="dalton-earnings-preview", params={"ticker": ..., "quarter": ..., "as_of": "<本稿 D>"})`（`<D>` 统一用财报发布的美东业务日，与草稿文件名一致）。
- `done=false` 时按 `missing` 先补齐再查（缺草稿或 `predictions.json` 就补写、校验未过就按输出修到 `predictions.py validate --strict` 通过、`drivers`/`debate` 缺本轮 source=tool 新版本就 `knowledge_update`、verdict 未写或 `trigger.kind` 不是 `earnings` 就 `knowledge_append_verdict`、check_draft 用了旧草稿就对最终稿重跑 `check_draft`、语言审查缺轮次或第 2 轮哈希对不上就补跑对应轮次的 `check_language`）；补不了的缺项只能汇报“未完成”并列出缺项与原因，不得汇报“完成”。
