<!-- DALTON-HOOK(docs-readme): this fork's README describes Dalton; the upstream LangAlpha README is linked below. -->
<p align="center">
  <img src="web/public/everflow/favicon.svg" alt="Everflow Dalton" height="80" />
</p>

<h3 align="center">Dalton：基金的 AI 研究分析师</h3>

<p align="center">
  它像一名新入职的分析师那样工作：学会投资团队的研究方法，覆盖公司，持续跟踪，<br>
  回答投资经理的问题，在周会上复盘并给出观点。它会自己安排研究，不用每次都由你来派活。
</p>

<p align="center">
  <strong>最新版本：Everflow 1.2</strong>（2026-12-07） ·
  <a href="docs/dalton/release-notes/2026-12-07.md"><strong>查看发布说明</strong></a>
</p>

<p align="center">
  <a href="#一分钟看懂"><strong>一分钟看懂</strong></a> ·
  <a href="#开始使用"><strong>开始使用</strong></a> ·
  <a href="#日常怎么用"><strong>日常怎么用</strong></a> ·
  <a href="#它会自己做什么"><strong>它会自己做什么</strong></a> ·
  <a href="#独立核心安装"><strong>独立核心安装</strong></a> ·
  <a href="#常见问题"><strong>常见问题</strong></a> ·
  <a href="docs/dalton/ARCHITECTURE.md"><strong>技术文档</strong></a>
</p>

---

## 一分钟看懂

把 Dalton 想象成一个**小型研究团队**：

| 角色 | 在系统里叫什么 | 负责什么 |
|---|---|---|
| **研究总监** | Chief of Staff（跨工作区协调角色），在 **Home** 主工作区 | 看全局：管理你的关注列表与覆盖名单、回答“今天哪些公司有变化”、“帮我比较 GOOGL 和 META 的云业务”，并把具体研究派给对应公司的分析师 |
| **公司分析师** | 每家公司一个**工作区**（比如 GOOGL 工作区） | 专门负责这一家公司：建覆盖、建财务模型、读公告、跟财报、写报告 |
| **档案柜** | 每个公司工作区里的**知识档案** | 记录这家公司的投资逻辑（Thesis）、核心争论、关键驱动因素、管理层、历次结论。分析师每次研究都在这份档案上接着做，持续累积认知 |
| **审稿人** | 独立审稿模型 | 正式报告发布前进行独立审阅：Everflow 部署使用另一家模型厂商交叉审稿；独立核心安装单模型部署时自动复用已配置主模型并记录审稿模式 |
| **你（PM）** | 审批人（PM，Portfolio Manager，基金经理） | 正式报告由拥有管理员权限的工作区所有者点击“批准”后发布 |

Dalton 和普通的 AI（Artificial Intelligence，人工智能）问答有三点不同：

1. **它有记忆，而且记的是“研究档案”，不是聊天记录。** 投资逻辑是什么、上次结论是什么、还有哪些问题待验证，都写在档案里，下次研究直接接着做。
2. **它会自己推进研究并私信汇报。** 打开“自动跟踪”后，有新公告、新研报、盘中股价大动、财报临近，它都会按档位自己处理，在档案里记下结论，并把重要结果推送给你（Everflow 部署支持飞书、Discord 与个人微信）。
3. **正式报告与财务模型有关卡。** 报告在完成与发布前经历两轮中文语言审查（只标问题不改原意）、模型优先的数字核验、独立审稿和审批；财务建模通过标准化工作流原地维护公式与格式、对照一致预期，并在满足复算与核验条件时结合 LibreOffice 与 `gridcraft` 双引擎复算交叉核验（否则按 LibreOffice 单引擎如实记录），草稿阶段只提示问题，方便你继续迭代。

> **一套代码，两种部署形态**：Dalton 同时支持 **Everflow 部署** 与 **独立核心安装**（Standalone Core）。核心版开箱提供研究工作区、知识档案、财务建模、关注列表、公开美股财报与宏观数据、公司 Wiki（知识库）、正式报告审校与监控面板，可部署在自有 Linux（类 Unix 开源操作系统）服务器；Everflow 部署在此基础上接入机构商业研报库、团队订阅模型池、多渠道消息网关与每日确定性数据看板。下文对仅在 Everflow 部署提供的扩展能力会注明「Everflow 部署」。

---

## 开始使用

### 1. 登录与成员档位

用浏览器打开团队的站点地址登录：

- **账号登录**：Everflow 部署支持名单内的公司邮箱密码登录与**一次性邀请链接**注册；独立核心安装内置本地多用户账号体系，部署完成后在首个管理员引导页创建首位管理员，再由管理员发出**管理员 / 内部成员 / 外部成员**三档一次性邀请链接（7 天有效、限用一次）。受邀人打开链接设置用户名和密码即可创建账号并登录。
- **成员档位与成员页**：所有登录模式统一在数据库维护成员名册与权限档位（管理员、内部成员、外部成员）。管理员进入 **设置 → 团队管理 → 成员与权限** 的「团队成员」卡片，即可查看全部成员及**凭据持有人**标记，并在线调整成员档位（调整数秒内生效，系统自动保留至少一位管理员与凭据持有人）。
- **登录前公开配置**：站点名称、认证方式与登录公开参数由后端在运行期统一下发，管理员调整部署品牌名后即时生效。

新账号默认使用中文界面，个人显示时区在网页首次登录时自动采用当前浏览器时区（未传或未识别时 Everflow 部署兜底为香港时区 `Asia/Hong_Kong`，独立核心安装默认为协调世界时 `UTC`），语言与时区均可在 **设置 → 个人设置 → 通用与外观** 修改；新账号默认开启研究总监向公司分析师派活时的自动交接，可在 **设置 → 个人设置 → 对话与助手** 随时调整。

### 2. 选择与连接 AI 模型

- **Everflow 部署**：首次登录引导页从团队已配置的模型里展示当前可用的精选模型（最多 5 档），附上**智能 / 速度 / 说人话**三项评分，默认推荐 **Gemini 4 Neon** 作主对话模型、**Gemini 4 Hydrogen**（低推理强度）作后台模型；进入对话或设置页后，Google Antigravity 渠道下的同系列模型合并为一行，选定系列后再按需切换思考强度（低 / 中 / 高 / 超高）。系统接入的模型以团队**订阅账号**为主，包括：
  - Anthropic Claude（订阅）
  - OpenAI GPT（ChatGPT 会员订阅，系统里叫 Codex）
  - Google Gemini（Antigravity 订阅）
  - xAI Grok（SuperGrok 订阅）
  - Meta Muse（订阅）
  - 智谱 GLM（Coding Plan 编码套餐订阅，现已支持 **GLM-5.4**）
  - 以及按量计费的 DeepSeek、MiniMax M4 等模型。
- **独立核心安装**：管理员或成员配置任意支持工具调用（Tool Calling）的模型 API（Application Programming Interface，应用编程接口）密钥或自定义网关即可完成首次引导；保存密钥时系统会自动探测所选模型的工具调用能力并展示结果，后台模型默认跟随主模型。部署方也可预先配置全局默认密钥，让成员开箱即用。
- **团队模型目录与价格来源**：管理员可在 **设置 → 团队管理 → 模型与供应商** 的「团队模型目录」在线新增、编辑、隐藏、退役或回滚模型，并登记价格来源（官方 / 估算 / 第三方）；对话选模浮窗与目录列表同步展示价格来源标签。
- **容错与备用切换**：
  - Antigravity 订阅遇短暂容量短缺时，系统会在首次输出前自动短暂退避重试，仍不可用时在网页提示由你决定是否更换模型；
  - 飞书、Discord、个人微信等消息渠道的人工私聊遇订阅冷却时（Everflow 部署），会在已授权的零现金订阅池内单轮自动改用下一个可用模型，并在回复开头注明；
  - **自动任务**遇订阅不可用时优先按个人备用列表切换，默认按团队 6 档备用链依次接续（详见 [external-onboarding.md](docs/dalton/features/external-onboarding.md)）；开启无人值守现金保底开关后，全部订阅冷却时可改用首个可用按量 API 模型完成回合（受个人与公司每日上限保护）。
- **团队共用凭据边界**：团队共用凭据模式下，模型连接、更新和断开由管理员在 **设置 → 团队管理 → 模型与供应商** 统一操作；普通成员在 **设置 → 个人设置 → 模型** 调整默认模型与备用列表即可。共享密钥的请求地址严格锁定在凭据持有人配置的地址或官方默认地址。

### 3. 团队集成凭据、连接器开关与数据源访问（管理员）

- **部署级凭据网页设置**：管理员在 **设置 → 团队管理 → 集成凭据** 可在线填写并加密保存（使用数据库对称加密且零回显）各项部署凭据与运行开关，包括：公开金融与 **SEC**（美国证券交易委员会）合规身份、搜索引擎与 **Firecrawl**（网页抓取服务）轮换密钥池、代码沙箱底座与云沙箱密钥、部署品牌与默认时区、消息渠道机器人凭据与网关运行开关（Everflow 部署）、兜底模型密钥、对话向量嵌入与 **ASR**（Automatic Speech Recognition，自动语音识别）转写参数。已由服务器环境变量提供的条目自动保持只读锁定。
- **个人连接器能力开关**：在 **设置 → 团队管理 → 集成凭据** 的「连接器能力开关」区，管理员可按需启停 **Google 日历**、**Gmail**、**飞书日历**、**飞书邮箱**四项个人连接器能力。能力开启后，成员在 **设置 → 个人设置 → 消息与渠道** 的「个人日历与邮箱连接」授权本人账号，即可在私密会话（本人 Home、私密工作区、一对一私聊与本人自动任务）中查询日程与空闲时间、检索并阅读本人邮件。
- **研究数据源访问范围**：管理员可在 **设置 → 团队管理 → 数据源访问** 逐项调整当前部署已加载研究数据源（含扩展插件）是否向外部成员开放；保存后立即更新后端策略并尝试通知研究宿主刷新，若通知未即时送达，研究宿主会按本地缓存自动刷新（默认有效期 10 秒）。

### 4. 看懂页面

- **左侧栏与工作区管理**：顶部可进入 **Home**（研究总监）、**行情中心**、**自动化**、**监控面板**；下方展示你的公司与行业工作区（覆盖结构与独立公司支持在浏览器自选排序与显示条数）。在工作区旁点击「三个点」菜单可打开「**工作区分享**」。点击左侧栏顶部搜索按钮（手机端在底部「更多」菜单）或按 **⌘K**（Windows/Linux 按 **Ctrl+K**）可全局搜索自己工作区里的对话和文档。仪表盘提供**持仓**视图供查看持仓。
- **行情中心与三档关注列表**：左侧栏「**行情中心**」提供个人三档**关注列表**（**核心 / 跟踪 / 雷达**），支持按档分组、一致预期估值三列对比、对话式调表、新建个人自定义指标列、保存多套视图预设、批量粘贴代码、**导出 CSV**（Comma-Separated Values，逗号分隔值文件），以及美股盘前、盘后扩展时段报价（取到有效且属于对应交易日的盘后成交时，夜间与休市沿用该盘后价并标注时间，否则保留基础快照）。点击「**各档策略**」（或进入 **设置 → 个人设置 → 覆盖结构**）即可统一配置每档的监控频率与「加入财报日历」开关。
- **覆盖一家新公司**：在 Home 里对研究总监说“把 NVDA 加进核心覆盖”或“开始覆盖 NVDA”，或在左侧栏新建工作区（研究总监也支持经确认卡片协助新建、改名或归档工作区）。新建公司工作区时，系统会执行**重复公司提醒**——内部成员比对团队已有工作区与覆盖单元，外部成员比对自己名下工作区，发现疑似同一家公司（如 `700.HK` 与 `0700.HK` 或中英文别名）时弹出提示，有查看权限的已有工作区可直接打开复用，也可确认继续新建。内部成员与管理员确认公司或行业归类后，系统尝试登记并绑定对应的**覆盖单元**（登记环节遇代码冲突等异常时，工作区照常创建，可稍后前往 **设置 → 个人设置 → 覆盖结构** 处理）。
- **对话区与移动端体验**：分析师的每一步操作（查数据、跑代码、读文件、制定计划）以清晰卡片展示；在当前会话已结束且符合条件的回复轮次可发起**分叉对话**开启新研究分支；在本人工作区或同事开放「可读写」的工作区中，可直接让分析师“把当前对话换成某某模型”，或在输入框左下角切换模型与思考强度；未发出的输入框草稿会自动保存在浏览器中（保留 7 天）。手机网页已全面适配触控与软键盘避让，底部汇聚核心入口与「更多」溢出菜单，文件面板、全屏交互图表与宽表格均可顺畅操作。
- **文件面板与 Memo（个人备忘录）面板**：文件面板展示工作区里的知识档案、模型 Excel、报告草稿与已发布报告，支持一次勾选或拖拽批量上传多个文件至工作区目录；Memo 面板管理并上传个人备忘录；支持在 **Markdown**（轻量级标记文本格式）、代码、**PDF**（Portable Document Format，便携式文档格式）、电子表格与图片预览上划词或框选发表评论。
- **监控面板**：核心版与 Everflow 部署均支持将工作区交互网页固定为常驻看板（支持四档可见范围、发布前资源完整性校验与底部「我分享的 / 分享给我的」视图）；由定时数据任务自动刷新的数据看板由数据任务能力控制（Everflow 部署默认开启，核心安装默认关闭）。

---

## 日常怎么用

### 直接说话

用平时和分析师说话的方式就行，不需要特殊格式。例如：

- 在 **GOOGL 工作区**里说：“Search 本季增速放缓主要是什么原因？和一致预期比怎么样？”
- 在 **GOOGL 工作区**里说：“用最新一季财报更新工作区里的财务模型，并与市场一致预期对比拆解差异。”
- 在 **Home** 里说：“这周我的覆盖池里有哪些公司出现了投资逻辑变化？”
- 在 **Home** 里说：“帮我看一下 NVDA 今天为什么跌了 6%。”（可直接查询，按需再建工作区）

### 管理你的关注列表与覆盖名单

每个人都有独立的个人**关注列表**，分**核心（Core）**、**跟踪（Watch）**、**雷达（Radar）**三档，和同事互不干扰。可在左侧栏「**行情中心 → 关注列表**」管理，也可以在 **Home** 直接对研究总监说话：

- **加减单家公司或改档位**：比如“把 NVDA、TSM 加进核心”、“把 BABA 调到跟踪”、“把某公司移出关注列表”，或从行业周报一键把感兴趣公司加入雷达档。系统会自动核对股票代码，补全公司名、市场和行业。
- **按描述加一组公司**：比如“帮我把市值 100 亿美元以上的美股半导体公司加到跟踪名单”。研究总监先筛出候选列表给你确认，你点头后加入，并按季度自动刷新提醒。
- **统一配置各档监控策略**：在「各档策略」或 **设置 → 个人设置 → 覆盖结构** 可分别设定核心、跟踪、雷达三档的盘中盯盘、每日增量、股价异动和「**加入财报日历**」开关（核心与跟踪默认加入财报日历，雷达默认关闭）。

### 财务建模（新建与滚动更新 Excel 模型）

Dalton 内置标准化财务建模能力（`dalton-model` 技能与 `company-model` 工作流），覆盖新建模型与存量模型滚动更新：

- **新建与原地更新**：支持按买方基金格式模板从零新建单公司 Excel（电子表格）模型，也支持在用户上传或工作区已有的单公司模型、多公司行业整本模型上按新财报原地扩列并更新实际数与预测。原文件始终保持只读，修改版按版本链递增保存至 `model/`（单公司如 `TICKER-model-v01.xlsx` → `v02`，行业整本沿原文件名递增）。
- **公式驱动与先独立建模再对照一致预期**：预测期金额全部由公式算出（修改预测通过调整驱动假设格完成），保留原工作簿样式、冻结窗格与非目标公司表缓存；先依据一手财报与管理层指引独立建模，再对照市场一致预期（外部参考快照与本方预测公式严格隔离），对超出阈值的差异逐项拆因并记录于变更记录表。
- **受控写值与双引擎复算核验**：行列结构扩展、列复制与样式由受控 `openpyxl`（Python 电子表格库）完成；单元格值与公式优先由 `gridcraft-cli`（电子表格命令行引擎）原地写入并合并回候选（单元格级样式引用不阻止 `gridcraft` 写值，样式仍由 `openpyxl` 补上；当计划含整列复制、显式指定 `openpyxl`、无单元格写入、未安装 `gridcraft-cli` 或写入失败时走 `openpyxl`）。复算核验在临时副本由 LibreOffice（开源办公套件）计算并选择性写回，仅当 LibreOffice 复算跑完（未失败、未跳过、未中途截断）、`gridcraft-cli` 打开并实际核验了单元格且差异明细未截断时才记为双引擎交叉核验，否则按 LibreOffice 单引擎如实记录。整套流程串联本轮范围检查、一手财报数字核验与独立审查（最多两轮修改回路），交付可读工作簿并在回复顶部列明剩余注意点。

### 常用的“快捷命令”

在输入框里打 `/` 会弹出命令列表。直接用大白话表达需求效果一样。最常用的几个：

| 命令 | 在哪里用 | 做什么 |
|---|---|---|
| `/initial-coverage` | 公司工作区 | **首次覆盖**：公司背景、行业、财务三镜头（净现金、隐含资产、股东回报三项“体检”）、估值历史四条线并行，产出买方 12 问初筛报告，并建立这家公司的知识档案 |
| `/full-coverage` | 公司工作区 | **完整覆盖**：事实底表、四条取证线、经标准化建模流程产出的带公式 Excel 模型（含 **DCF**〔Discounted Cash Flow，现金流折现模型〕）、12 问备忘录与审稿闭环 |
| `/bullbear` | 公司工作区 | 多空分析：一致预期对比 2–4 个核心争论、预期修正与催化剂 |
| `/dalton-earnings-preview` | 公司工作区 | 财报前瞻：给出可以事后核对的预测清单 |
| `/dalton-earnings-flash` | 公司工作区 | 财报快讯：发布后第一时间的解读和初步结论 |
| `/dalton-earnings-deep` | 公司工作区 | 财报深度点评：八段式点评、投资逻辑校准；已有财务模型时经标准建模流程滚动更新 |
| `/dalton-filing-review` | 公司工作区 | 读一份公告（美股 SEC、港股、A 股）并给出结论 |
| `/dalton-stock-move` | 任何地方 | 解释一次大的股价异动：先查今天和昨天的新闻与 X（社交平台）搞清楚发生了什么，再查公告、研报并区分板块共振与公司自身原因 |
| `/dalton-call` | 公司工作区 | 高确信度（Conviction）观点：先过六道证据检查（逻辑完整、分歧落到驱动因素、三情景估值算清等），再给情景加权收益和仓位建议；证据不足时只陈述事实 |
| `/pm-qa` | 任何地方 | 按五段式回答投资经理关于覆盖公司的问题 |
| `/weekly-review` | Home | 覆盖池周度复盘 |
| `/topic-research` | Home | 跨公司主题研究，比如“AI agent 对搜索广告的影响” |
| `/dalton-director` | Home | 让研究总监扫一遍覆盖池，按紧急程度在当天预算内派活 |

> 正式报告与日常笔记的中文语言审查会在收尾流程自动执行，也可以直接对分析师说“帮我做中文语言审查”。

### 读懂知识档案

每个公司工作区的根目录下有这些文件。**这是分析师对这家公司的全部认知**：

| 文件 | 内容 |
|---|---|
| **thesis.md** | 投资逻辑：核心观点、支撑证据、什么情况下会证伪 |
| **debate.md** | 市场上的核心争论，以及多空双方各自的论据 |
| **drivers.md** | 关键驱动因素和跟踪指标（比如 Search 的点击量和单次点击成本、云的积压订单），以及最近读数和来源 |
| **management.md** | 管理层和他们的指引风格 |
| **agenda.md** | 研究议程：尚未回答的问题、下一个验证点和时间 |
| **lessons.md** | 复盘教训 |
| **verdicts.md** | 研究的**结论记录**（最近 60 条），每条用五个词之一：无变化 / 强化 / 削弱 / 证伪 / 新论点 |
| `published/` | 已正式发布的报告（发布后保持不可变） |
| `drafts/` | 报告草稿 |
| `model/` | 财务模型 Excel |

**想修改档案，最直接的做法是告诉分析师**，比如“把 thesis 的第二个支柱改成……”，它会按规范写入并留下修改理由。如果你直接编辑了这些 Markdown 文件，系统会保存你的修改并提醒分析师合入，合入后正式档案才更新。档案的每个版本都会留底，可以随时回看改动与理由。

### 日常笔记和正式报告

- **日常与起草保持 Markdown**：日常笔记（写在 `research/`）和报告草稿（写在 `drafts/`）平时都保持 Markdown 格式。如果在设置里把输出格式选为 **HTML**（HyperText Markup Language，超文本标记语言），正式发布时还会生成一份排版好的同名网页文件。
- **日常笔记**：财报快讯、公告点评、异动解释、增量检查等，写在工作区的 `research/` 里并直接在对话中给出结论，自动落盘、无需审批。
- **正式报告**：首次覆盖、完整覆盖、多空报告、深度点评、调整观点等，先写成 `drafts/` 里的草稿，经过发布流程后进入 `published/`。

### 发布一份正式报告

1. 让分析师写报告，草稿放在 `drafts/` 里。
2. 在报告收尾与提交发布的过程中，会依次经过三道把关：
   - **语言审查（两轮，只标不改）**：检查草稿里有没有空洞套话、缺少数字支撑的程度词、多余的中英混杂、生硬翻译腔或逻辑跳步。审查工具只在清单里标出原句和修改建议，由分析师改完后再过第二轮复核（日常研究笔记和自动推送稿同样执行两轮语言审查）；
   - **数字核验**：草稿阶段采用模型优先核验给出写稿参考；正式发布时逐个核对数字、单位、币种和比率与出处（档案证据、已重算的 Excel 单元格、原始披露文件），当未核实与冲突均为 0 时通过核验，汇率折算、估计或假设类数字会列出来交由审批人判断（Everflow 部署的核验与语言审查默认采用 **Gemini 4 Hydrogen（中）**）；
   - **独立审稿**：Everflow 部署由另一家模型厂商独立审阅；独立核心安装单模型部署时自动复用已配置主模型并记录审稿模式。审稿提出修改意见或判定阻断时，报告留在待修订状态，修订并再次通过独立审稿后才会进入审批；工作流内最多执行两轮自动修订复审，仍未通过时停止自动提交，把审稿意见交给审批人确认处理。
3. 数字核验和独立审稿均通过后，对话里会弹出**发布审批卡片**，列出核验结果与审稿意见，由拥有管理员权限的工作区所有者点击“批准”生效。
4. 批准后，报告写入 `published/` 永久保留，需要更正时发布新版本。

自动任务或同事发起并通过独立审稿的待审批报告会放进工作区所有者的待办议程，由具备管理员权限的所有者在本人会话中继续审批。

### 对话分享、工作区协作、多渠道互动与外部 AI 客户端

- **对话分享两档制（内部可见 / 公开可见）**：
  - 点击对话的分享按钮可按受众选择「**内部可见**」或「**公开可见**」。
  - **内部可见**（面向内部成员与管理员）：可按需开放对话引用的工作区文件浏览与下载，链接在飞书等聊天软件预览时可展示对话标题，正文与文件需内部成员登录查看；
  - **公开可见**（所有成员均可为本人对话创建）：仅分享对话文字，系统自动脱敏工具调用、思考过程、工作区文件与受控图片，并支持「预览访客视角」提前核对分享边界；
  - 分享链接的回放完整展示内联交互图表（按分享权限控制下载）以及自动任务的汇报轮次。
- **工作区共享与同事跨区协作（Everflow 部署）**：
  - **账户级研究总监协同**：在 **设置 → 个人设置 → 对话与助手 → 工作区协同共享** 控制（内部成员默认开启），开启后同事的研究总监可向你名下公司工作区派活或提问；
  - **工作区级网页访问**：在左侧栏工作区「三个点」菜单打开「**工作区分享**」，可分别设为 **不可见（默认）/ 仅可读 / 可读写**，同事在左侧栏「团队」分组按授权档位查看或开新对话；
  - **分析师跨工作区读取**：开启同事协作后，工作区分析师在双方均拥有权限的范围内也可检索、阅读并安全复制同事共享工作区的资料；读取同事资料后系统会自动暂停自动外发，待工作区主人在网页手动发布确认后解除；
  - **`Home` 主工作区始终保持个人私有。**
  - **外部成员访问边界**：外部成员在本人工作区照常使用技能与已获开放的数据源（由管理员在 **设置 → 团队管理 → 数据源访问** 管理），其工作区默认仅本人可见，由本人主动开启网页共享后才对内部成员按档位可见；正式报告发起与团队历史讨论归档面向内部成员与管理员开放。
- **飞书、Discord 与个人微信互动（Everflow 部署）**：
  - 支持在飞书、Discord 与**个人微信**直接向 Dalton 提问并接收推送。每位成员可在 **设置 → 个人设置 → 消息与渠道** 的「**我的微信**」独立扫码连接自己的微信账号（管理员在 **设置 → 团队管理 → 团队渠道与运维** 管理团队微信接入与飞书群 / Discord 频道）。
  - 群聊中 `@机器人` 自动开话题，话题内发起人后续追问可直接发送；机器人收到消息后即时给出「正在处理」状态反馈；
  - 私聊回复自动附带本轮写入的工作区产出文件与系统图表快照（支持深链直达网页），群聊与正文中的工作区路径自动转为登录后可打开的网页链接；飞书单文件支持较大附件流式收发（入站约 100 MB、出站约 30 MB）。
- **读写飞书文档与归档到公司 Wiki**：
  - 发送飞书文档或知识库链接即可直接读取（Everflow 部署），当你明确要求写成或追加飞书文档时执行写入并自动授权团队群与本人邮箱；外部成员可只读访问管理员在 **成员与权限** 中开放的飞书知识空间。
  - 对研究总监或分析师说“把这份资料归档到公司 Wiki”即可预览并去重入库；独立核心安装也默认内置开源的公司 Wiki 检索与入库服务。
- **从外部 AI 客户端连接 Dalton（远程 MCP 网关，按需开启）**：
  - 管理员开启远程 **MCP**（Model Context Protocol，模型上下文协议）网关能力后，成员可在 ChatGPT、Claude、Claude Code、Codex、Cursor 等外部客户端中通过标准 **OAuth 2.1**（开放授权协议 2.1）浏览器登录，或使用个人访问令牌连接 Dalton，按本人账号权限与数据源范围调用数据与研究能力。网页端的授权与令牌管理卡片位于 **设置 → 个人设置 → 消息与渠道**（当前版本下，该分组在已启用渠道网关总开关、任一消息渠道、个人日历/邮箱连接器或存在历史连接时显示）。

---

## 它会自己做什么

### 自动跟踪

个人关注列表分三档：**核心（Core）**、**跟踪（Watch）**、**雷达（Radar）**。可在「各档策略」中为每一档自定义监控节奏，默认对打开“自动跟踪”的公司安排三件事：

| 任务 | 什么时候 | 做什么 |
|---|---|---|
| **日常巡检** | **核心**：周一至周五 6:00–20:30 每 30 分钟一次；**跟踪**：周一至周五 7:30 每天一次（美股按美东时间，A 股和港股按北京时间） | 先做一轮低成本检查：默认检查美股 SEC 公告、议程到期验证点与财报日（开启港 A 股能力的 Everflow 部署同步检查巨潮公告）。无新动态即跳过，有事才唤醒分析师处理 |
| **内部来源与每日增量** | 北京时间 11:00：核心周二至周六每天一次（对应美股周一至周五收盘后）；跟踪周六一次 | 扫描已启用的内部研究来源（核心安装默认含公司 Wiki；Everflow 部署扩展覆盖专家访谈、独立研究、销售纪要、**TMT**〔科技、媒体与通信行业〕纪要与卖方研报，其中 AlphaEngine 增量按日期边界续采）、一致预期变化与新公告。无实质变化记“无变化”后结束 |
| **股价异动提醒** | **仅在常规交易时段**，股价较前收盘涨跌达到 ±4% 时（每个交易日上涨、下跌各最多触发一次） | 先查今天和昨天的新闻与 X 搞清楚发生了什么，再查公告、研报与纪要并做同业和板块对比；纯大盘或板块共振记“无变化”静默存档，有公司自身催化才推送提醒 |

**财报日历**确认财报日期后，会为核心档且开启「加入财报日历」的公司自动排好“财报三连”：财报前 3 个工作日早上 8:00 做前瞻，发布后 30 分钟出快讯，发布后下一个工作日晚上 8:00 做深度点评。

分析师每次处理完成后会在 **verdicts.md** 记一条五词结论并更新研究议程；每个自动任务均可单独设定使用的模型和思考强度。

### 自动化页面与结果私信推送

<<<<<<< HEAD
- **自动化页面管理**：左侧栏「**自动化**」将「**需要处理**」置顶常驻，支持搜索、分组加载、忽略失败与手动「**立即运行**」（预检判定无新信号正常跳过时会立即清理旧失败提示）。推送设置收拢在右侧详情页，个人自定义任务与公司任务（由管理员在详情页维护）均可清晰查看推送内容与接收目标。
- **直白中文推送卡片（Everflow 部署及启用渠道能力的实例）**：重要自动任务（财报前瞻/快讯/深度点评、有实质催化的股价异动、周度复盘与财报日历周报）跑完后，推送卡片以直白中文结论（如“原看法增强”）与「查看完整内容」按钮直达原对话（支持飞书、Discord 与个人微信；执行历史同步呈现投递成功、重试中或失败详情）。
- **个人推送与团队运维通知（启用渠道能力时生效）**：每位成员在 **设置 → 个人设置 → 消息与渠道** 管理个人推送总开关与绑定账号；管理员在 **设置 → 团队管理 → 团队渠道与运维** 的「**运维通知接收位置**」统一配置系统告警、报告任务与数据任务失败提醒的接收位置。
=======
**Self-host on Kubernetes.** Manifests for the backend, the web app and the optional SSH tunnel gateway, with a guide from building the images to a running turn, are in [deploy/k8s](deploy/k8s/README.md).

**Read the docs.** [What is LangAlpha](https://docs.langalpha.ai/get-started/what-is-langalpha/) tours the product, and the [CLI reference](https://docs.langalpha.ai/cli/overview/) covers `langalpha` (`la` for short) for terminals and scripts.
>>>>>>> upstream/main

### 研究总监与财报日历

研究总监（Home）可在周一至周五早上 7:30（北京时间）结合价值、紧急程度与上次研究时间在当天预算内派活；周六上午 10:00 做覆盖池周度复盘（启用公众号文章库能力的 Everflow 部署同步纳入公众号文章库检索）。每位有关注列表的用户在自己的 Home 都有独立的**财报日历**任务（周六早上 9:00 运行），按本人关注列表里开启了「加入财报日历」的标的核实官方财报日期，更新财报日历视图并为核心标的排好“财报三连”。

---

## 它能用哪些数据

<<<<<<< HEAD
### 通用数据源（独立核心安装与 Everflow 部署共用）
=======
| Key | Unlocks |
| --- | --- |
| `FMP_API_KEY` | Fundamentals, financial statements, macro and analyst data ([free tier](https://site.financialmodelingprep.com/)) |
| `DAYTONA_API_KEY` | Cloud sandboxes from [Daytona](https://www.daytona.io/). Without it, sandboxes run in local Docker. Each resource tier builds its own snapshot on first use, or run `make daytona-snapshots` to prebuild them |
| `E2B_API_KEY` | Cloud sandboxes from [E2B](https://e2b.dev/), used when no Daytona key is set. Stopping pauses the sandbox and it resumes in about a second. Each resource tier builds its own template on first use, or run `make e2b-templates` to prebuild them. Set `E2B_DOMAIN` (or `E2B_API_URL` and `E2B_SANDBOX_URL`) for a self-hosted E2B, and `sandbox.e2b.max_timeout` in `agent_config.yaml` to your plan's longest run (Hobby 3600 s, the default; Pro 86400 s). Archive is Daytona only. Platform secrets need `E2B_SECRET_NAMESPACE` and a `header` on each catalog entry |
| `sandbox.offered_providers: ["ssh"]` in `agent_config.yaml`, with `BYOK_ENCRYPTION_KEY` and `PREVIEW_PROXY_BASE_URL` | Computers on your own Linux machines and Macs. Each user authorizes one client key on a VPS, cloud VM, server or Mac (with Remote Login on) and adds it by address or with a one-line command run there; the agent works there as the login user, in a folder of its own, with a Python runtime it installs under `~/.langalpha` on the first start, downloaded from GitHub and PyPI. The server connects only to public addresses unless `sandbox.ssh.allow_private_addresses` is on, which a machine on your own network, or the one running LangAlpha, needs. By default no key this server holds is sent to the machine, so the built-in data tools that need one (FMP) answer `client_unavailable` there, and the keyless ones (Yahoo Finance) work as anywhere. On a deployment you alone use, `sandbox.ssh.trusted_host: true` sends the machines the same keys as any other computer |
| `BYOK_ENCRYPTION_KEY` and the `claude-code` extra | Claude threads on your own Claude plan through Claude Code, on by default (`features.claude_code_runtime.enabled: false` in `config.yaml` turns it off). The backend needs the `claude-code` extra, which the Docker images leave out by default: run `uv sync --extra claude-code` on your host, or build the images with `INSTALL_CLAUDE_CODE=true` (set it in `.env` for `make up`; it adds about 400 MB to the backend image). Restart the backend, then open Settings → Model access → Connect a subscription → Claude Code and add a setup token: sign in with Claude there, or paste a token you made with `claude setup-token` on any machine. That token is a separate credential made for LangAlpha, stored encrypted for your account: the runtime never reads, refreshes or writes your own Claude Code sign-in. Until a token is saved, the Claude Code models point you to Model access |
| `R2_*`, `S3_*` or `OSS_*`, with `storage.provider` | Object storage on Cloudflare R2, AWS S3, Alibaba OSS or MinIO. Holds workspace file snapshots, Drive files, attachments, skill archives, large transcripts and chat widget data, and serves downloads over signed links. Without a bucket these bytes stay in Postgres and chart image capture is off |
| `TAVILY_API_KEY`, `SERPER_API_KEY`, `EXA_API_KEY`, `PARALLEL_API_KEY`, `BOCHA_API_KEY`, `DEEPSEEK_API_KEY` | Web search. The engine is chosen by `search_api` in `agent_config.yaml` (default `tavily`) or per user in Settings |
| `FIRECRAWL_API_KEY` | Upgraded web fetch and site crawling. The built-in crawler needs no key |
| `X_BEARER_TOKEN` | X post search and thread lookup. Add it as a vault secret on the Plugins page |
| `LANGSMITH_API_KEY`, `OTEL_EXPORTER_OTLP_ENDPOINT` | Tracing and metrics |
>>>>>>> upstream/main

| 类别 | 来源 |
|---|---|
| 美股公告与财报 | **SEC EDGAR**（美国证券交易委员会电子披露系统）：10-K、10-Q、8-K、Form 4 等，含结构化财务数据与原文提取（独立开源插件 `dalton_sec`） |
| 宏观数据 | **FRED**（Federal Reserve Economic Data，美联储经济数据）与美国财政部公开数据（独立开源插件 `dalton_macro`） |
| 基础行情与一致预期 | 核心安装以 Yahoo Finance 为主（实时报价、财务报表、一致预期、股票筛选；美股盘前与盘后由扩展时段补全，仅在取到有效且属于对应交易日的盘后成交时于夜间与休市沿用并标注时间，否则保留基础快照），可选 **FMP**（Financial Modeling Prep，金融数据接口）作补充；Everflow 部署在美股与部分 A 股路由优先走已配置的 `langalpha-data` 与 Tushare，再回退 Yahoo Finance / FMP |
| 公司知识库 | 公司 Wiki（开源研究宿主提供检索与入库能力，支持图片索引与跨库联搜） |
| 网页检索与抓取 | 搜索引擎与内置网页正文抓取，可选 **Firecrawl**（支持多密钥主备轮换）在防爬或动态页面自动接力 |
| 个人日历与邮箱（按部署开关启用） | 个人 Google 日历 / 飞书日历（查日程与空闲时间）、个人 Gmail / 飞书邮箱（私密会话只读检索与阅信） |

### Everflow 部署专属扩展数据源

| 类别 | 来源 |
|---|---|
| 港股与 A 股公告、行情与财务 | 巨潮资讯（A 股、港股法定公告与 PDF 原文，支持单日续采翻页）、港交所披露易、行情、资金流、两融、龙虎榜、股东、分红回购、**AH 溢价**（同一公司 A 股相对港股的股价溢价） |
| 卖方研报与会议纪要 | **AlphaEngine**（支持多账号额度自动切换、团队缓存与机构录会预约） |
| 专家访谈 | **Guidepoint**（专家匿名，只写职务，引用原话不超过 20 个词） |
| 彭博终端数据 | 彭博（Bloomberg）导出只读数据序列 |
| 内部研究资料与公众号库 | 卖方销售纪要、TMT Breakout（科技行业每日纪要）、FUNDA AI（独立研究）、**公众号文章库**（本地索引关键词 + 向量混合检索，不额外消耗在线研报额度） |
| 业绩电话会转写 | 独立转写服务（支持会议录音转写与整理） |
| 社区与舆情 | 雪球、员工评论（Blind 等）、X（跨账号搜索与固定账号时间线） |
| 市场结构与情绪看板 | 美股/A 股板块轮动、A 股盘中监测、港股动量指数、市场情绪与拥挤度看板（含 JEPQ—QQQ 价差速览） |
| 团队历史讨论归档 | 截至 2026-11-18 沉淀的团队讨论**只读知识卡片归档**（约 4.28 万张），在 **设置 → 个人设置 → 对话与助手** 或工作区共享设置按需开启 |

系统每天早上给已启用的常规数据源做一次体检，把可用性与最新资料日期同步给分析师。

---

## 费用和额度

- **Everflow 部署**：大部分模型走团队**订阅账号**，系统记录“名义成本”供参考；少数按次付费的模型和工具受**每日现金额度**限制（默认每天 100 美元），按实际模型与逐次调用核实结算。额度用完后自动任务暂停至次日，手动对话给出提示。开启无人值守现金保底开关后，订阅全部冷却时改用按量模型单日另有个人 $2 / 公司 $10 限额保护。
- **独立核心安装**：使用客户自带的模型 API 密钥（BYOK，Bring Your Own Key），同样支持每日美元预算上限与消费明细核算。
- 在 **设置 → 个人设置 → 用量与预算** 可随时查看今日个人已用、每日上限与费用明细。

---

## 独立核心安装

<<<<<<< HEAD
如果你想在自己的 Linux 服务器（Ubuntu 22.04/24.04 或 Debian 12，Docker ≥ 28.0）上独立部署 Dalton 核心版：
=======
| Store | What it holds |
| --- | --- |
| Memory | Durable preferences and findings, per user and per workspace. The agent manages these proactively: it saves what it learns about you and your work, and updates or removes entries that go stale |
| Profile | Your portfolio, watchlist and preferences, as JSON files the agent reads and updates |
| Automations | One JSON file per automation. The agent creates, edits or pauses one by writing its file; the server validates each save before it takes effect and reports a refused one in the tool result |
| Workflows | Saved workflow scripts the agent can run by name, edit or add to |
| Drive | Files of your own that you and the agent both read and edit, from any workspace. A file marked as a memo keeps every version, with who changed it and why |
| Transcripts | Every past thread, searchable, so the agent can look up what it did last week. Read-only |
>>>>>>> upstream/main

1. 使用发行包或仓库脚本 `scripts/standalone/init.sh` 完成初始化（自动生成密钥、写入配置并按需构建代码沙箱镜像；全新安装含回环入口默认启用内置本地多用户账号登录与首位管理员引导）；
2. 按 [独立核心版部署手册](docs/dalton/dev-guide/STANDALONE-DEPLOY.md) 使用核心 Compose 叠加配置，先执行 `docker compose ... build` 构建后端与边缘网关镜像（前端在 `deploy/standalone/Dockerfile.edge` 内构建并打入镜像），再执行 `docker compose ... up -d` 启动全套服务；
3. 支持本机回环 HTTP（超文本传输协议）、内网自签证书、公网自动 **HTTPS**（超文本传输安全协议）或自有证书四种入口模式，内置在线备份（`scripts/standalone/backup.sh`）、空机恢复（`scripts/standalone/restore.sh`）与原地平滑升级（`scripts/standalone/upgrade.sh`），工作区文件默认存于内置对象存储（MinIO）；
4. 只需配置至少一个支持工具调用的模型 API 密钥，即可完整使用研究工作区、知识档案、财务建模、关注列表、公开 SEC 财报与宏观数据、公司 Wiki、报告审校发布与工作区网页监控面板。

完整安装、TLS（传输层安全协议）配置、备份恢复与升级步骤请阅读 [独立核心版部署手册](docs/dalton/dev-guide/STANDALONE-DEPLOY.md)。

---

## 常见问题

**支持哪些市场？股票代码怎么写？**
股票代码识别支持美股、港股与 A 股（直接写 `META`、`0700.HK`、`600519` 或公司中文名均可）。核心安装默认提供美股 SEC 财报与 Yahoo Finance 全球行情；港股与 A 股专用公告、资金流与财务问答由 Everflow 部署的港 A 股扩展能力提供。

**我手上有研报 PDF、访谈纪要或自己的 Excel 模型，怎么给它？**
在对话框里作为附件发给分析师，或在**文件面板**一次勾选或拖入多个文件批量上传到工作区的 `sources/`（资料）、`model/`（模型）目录；个人备忘录文件可在 **Memo 面板**上传。已有 Excel 模型可直接要求分析师“基于这份模型按最新财报更新”，原文件保持只读并生成新版本。

**深度报告要跑很久，中途可以关掉网页吗？**
可以。任务在服务器上运行，关掉网页或切到别的工作区都不影响，回来后结果都在。单个对话最多同时跑 8 个后台子任务，多出来的会自动排队等待。如果任务中途被系统中断，直接对分析师说“继续”，它会跳过已完成步骤接着续跑。

**分析师说的数字可信吗？**
引用的来源会显示成卡片，可以点开看原文。对草稿，可以让分析师“核验一下这份草稿”，系统会通过模型优先核验生成核验报告和标注副本。正式发布时，未核实和矛盾的数字需要清零，并且要经过两轮中文语言审查、独立审稿和审批。

**我直接改了 thesis.md，分析师会知道吗？**
会。系统会保存你的修改，并提醒分析师把它合入正式档案；在合入之前，正式档案保持原版。更省事的做法是直接对分析师说你想怎么改。

**对话分享的「内部可见」和「公开可见」有什么区别？**
「内部可见」供内部成员与管理员使用，可按需允许内部同事浏览或下载对话中引用的工作区文件，链接预览可展示对话标题，正文与文件需内部成员登录查看。「公开可见」面向所有人提供纯文字分享，系统自动隐藏工具调用、思考过程、工作区文件与受控图片，外部成员也可为自己的对话创建公开可见链接。

**怎么把工作区共享给同事，或者调整成员权限档位？**
同事工作区共享与跨区协作由同事共享能力控制（Everflow 部署默认开启，核心安装默认关闭）。每个公司工作区默认在同事的网页左侧栏隐藏；想让同事在左侧栏「团队」分组看到某个公司工作区，在左侧栏点击该工作区旁的「三个点」菜单选择「**工作区分享**」，将网页访问设为「仅可读」或「可读写」即可（`Home` 主工作区保持个人私有）。管理员可在 **设置 → 团队管理 → 成员与权限** 查看团队成员并在线调整档位（管理员 / 内部成员 / 外部成员），在 **设置 → 团队管理 → 数据源访问** 逐项管理外部成员可读的研究数据源。

**怎么连接个人微信、个人日历或个人邮箱？**
在管理员开启对应能力开关后，前往 **设置 → 个人设置 → 消息与渠道**：在「**我的微信**」卡片扫码即可连接个人微信（Everflow 部署）；在「**个人日历与邮箱连接**」卡片授权 Google 日历、Gmail、飞书日历或飞书邮箱，授权后可在本人私密会话中直接查询日程或检索邮件。

**怎么在 ChatGPT、Claude、Codex 或 Cursor 里连接 Dalton？**
管理员启用远程 MCP 网关能力后，在外部 AI 客户端添加站点的 `/mcp` 地址并按提示通过浏览器 OAuth 2.1 登录（或使用个人访问令牌通过请求头鉴权），即可按本人账号权限直接调用 Dalton 的数据与研究工具。网页端的授权与个人访问令牌管理卡片位于 **设置 → 个人设置 → 消息与渠道**（当前版本下，该分组需同时启用渠道网关总开关、任一消息渠道、个人日历/邮箱连接器或存在历史连接才会显示）。

<<<<<<< HEAD
**模型页面显示“请重新连接”？**
团队共用凭据模式下，由管理员在 **设置 → 团队管理 → 模型与供应商** 重新授权；联系管理员重连即可。
=======
The **data provenance** layer records every source the agent touches, outside the model's context: market data and MCP calls, whether the model calls a tool directly or the agent's Python or Bash calls it in the sandbox, web searches and fetched pages, SEC filings, and the files and memory the agent reads. Each record carries the provider, the redacted arguments, a timestamp and a fingerprint of the result, keeps the result itself up to 64 KB, and is tied to the turn and to the agent, main or subagent, that made the call. The Sources panel lists them per turn, and the API returns the same records, so an answer can be checked against what it was built on.
>>>>>>> upstream/main

**仪表盘里的“持仓”能直接下单吗？**
仪表盘上的“持仓”专用于查看持仓；Dalton 专注投研分析，所有交易决策由投资人自行在券商端执行。

**我想查团队以前在群里讨论过的观点（Everflow 部署）？**
团队记忆默认关闭：在 **Home** 问研究总监时，先去 **设置 → 个人设置 → 对话与助手** 打开「共享团队历史研究记录」；在**公司工作区**问分析师时，先在该工作区的「工作区分享」设置里打开「团队记忆」，再直接提问即可检索历史只读知识卡片并标明出处。

---

## 给技术同事

<<<<<<< HEAD
- 开发与运维文档总目录：[docs/dalton/README.md](docs/dalton/README.md)
- 系统架构与模块地图：[docs/dalton/ARCHITECTURE.md](docs/dalton/ARCHITECTURE.md)
- 运维与生产部署手册：[docs/dalton/OPERATIONS.md](docs/dalton/OPERATIONS.md)
- 开发规范与双形态分离原则：[docs/dalton/DEVELOPMENT.md](docs/dalton/DEVELOPMENT.md)
- 独立核心版部署手册：[docs/dalton/dev-guide/STANDALONE-DEPLOY.md](docs/dalton/dev-guide/STANDALONE-DEPLOY.md)
- Dalton 构建在开源项目 LangAlpha 之上，上游的说明见 [README.zh-CN.md](README.zh-CN.md) 或 [ginlix-ai/langalpha](https://github.com/ginlix-ai/langalpha)。
=======
**Workflows** carry scale further. For a large study the agent runs a workflow, a short JavaScript program that fans work out to subagents with `agent()`, `parallel()` and `pipeline()` in a sandboxed QuickJS runtime on the server. It can run a saved workflow by name or write a new one on the spot. The program, not the conversation, is the loop, so a hundred-company screen does not cost a hundred turns, though it still spends the tokens of a hundred subagents.

<p align="center">
  <img src="https://raw.githubusercontent.com/ginlix-ai/LangAlpha/main/assets/readme/diagrams/teams.webp" alt="The main agent, whose context holds only the thesis, the plan and the findings, hands work to subagents and to a workflow that fans out to a hundred agent() calls; each sends back its findings, not its tool calls, and the subagents share the workspace files" width="880" />
</p>

### How the context is built

Every model call is assembled in layers, ordered from most stable to most volatile, so a long session keeps hitting the provider's prompt cache.

<p align="center">
  <img src="https://raw.githubusercontent.com/ginlix-ai/LangAlpha/main/assets/readme/diagrams/context.webp" alt="One model call as five layers from most stable to most volatile: tools, system prompt, a frozen thread baseline, history and a market-stamp tail, with a cache point after each of the first four" width="880" />
</p>

- **System prompt.** One template, rendered at the guidance level of the model in use.
- **Thread baseline.** Read once when a turn starts, then frozen: the workspace, your profile, the MCP server roster, the skills manifest, `agent.md` and both memory tiers. When one of them changes later, the agent gets a short row saying what changed and the baseline stays byte-identical. It is rebuilt after a compaction or once 20 rows pile up.
- **Runtime rows.** Each turn opens with a row giving the time, the market session when it changed, and how long it has been since the last turn, sent the way each provider expects.
- **Steering.** A message you send while an agent works, main agent or subagent, lands before its next model call.
- **Compaction.** Old tool arguments are trimmed first, with the originals kept as files. Near the model's limit, older turns fold into a summary, the full transcript is saved, and the summary tells the agent where to read it.

### Models

LangAlpha isn't tuned only for frontier models. The same tools and middleware drive every model, so an open-weight model can get you comparable results at a fraction of the cost. Switch providers mid-thread, and a failed call retries, then falls back to a model you configure.

Most providers accept the Chat Completions format, but for several it is a compatibility layer that drops what matters. For each provider, LangAlpha picks the API format that serves its models best, such as the OpenAI [Responses API](https://platform.openai.com/docs/api-reference/responses) for OpenAI and Codex, and the Anthropic [Messages API](https://docs.anthropic.com/en/api/messages) for Claude, Kimi, MiniMax and DeepSeek. Two things drive the choice:

- **Thinking is preserved.** Reasoning returns to the model within a turn and across turns, in its provider's own form: Anthropic's signed thinking blocks, OpenAI's encrypted reasoning items, GLM's reasoning text.
- **Runtime context rides the right channel.** The harness feeds the model a lot of runtime context. It goes as a `developer` message on OpenAI-shaped APIs and a mid-conversation `system` message on Anthropic and GLM, which honor it, and inside the user message elsewhere.

Three dials tune each model, set account-wide or per model in Settings:

- **Prompt guidance.** Frontier models get a lean prompt; smaller models get a detailed one with worked examples and step-by-step procedures. Both come from one template, so they never drift apart.
- **Reasoning effort.** One scale from `none` to `max`, written to each vendor's own parameter and stepped down to the nearest level a model offers. Override it for a single message from the composer.
- **Compaction profile.** Eight presets, from 100K to 750K tokens, set how early a long thread is compacted. By default Claude and GPT compact at 500K and other models at what their context window affords.

| How you connect | Providers |
| --- | --- |
| Subscription sign-in | Claude (Claude Code), ChatGPT (Codex) |
| Coding plans | Kimi, GLM, MiniMax, OpenCode Go |
| API key | OpenAI, Anthropic, Gemini, DeepSeek, Qwen (DashScope), Kimi (Moonshot), GLM (Zhipu), MiniMax, OpenRouter, Groq, Cerebras |
| Local | Ollama, LM Studio, vLLM |

Keys and OAuth tokens are encrypted at rest with pgcrypto.

### Skills and plugins

Skills follow the [Agent Skills](https://agentskills.io/specification) specification and plugins the [Agent Plugins 1.0.0](https://agent-plugins.org) format. The built-in MCP servers and skills ship as plugin bundles in [`plugins/`](plugins/), the same format you upload or install from a git URL on the Plugins page. On top of the standards, LangAlpha adds:

- **Skills load on demand.** The prompt carries one manifest line per skill, and the full skill loads by slash command or when the agent reads its `SKILL.md`. Tools a skill brings, such as the automation tools, stay hidden until it loads.
- **Your skills, your commands.** Upload a skill as a zip and give it a slash command of your choosing, or have the agent install one from GitHub into a workspace.
- **One extension block for plugins.** `mcp.json` stays closed to the format's own fields. Everything LangAlpha adds sits in `plugin.json` under `extensions["ai.langalpha"]`, the format's one extension point: a `description` and an `instruction` per server, which reach the prompt; a `tool_exposure_mode` of `summary` or `detailed`, for how much of each tool the agent sees up front; and `secrets`, naming each credential a server needs and where it binds. Strip the block and the package still installs in any Agent Plugins host. Details in [`plugins/README.md`](plugins/README.md).
- **Third-party servers run isolated.** A server whose code LangAlpha does not own launches through pinned `uvx` or `npx`, never from the app's own environment, so an SDK upgrade on one side cannot break the other.

<p align="center">
  <img src="https://raw.githubusercontent.com/ginlix-ai/LangAlpha/main/assets/readme/plugins-builtin-packages.webp" alt="Packages tab of the Plugins page, listing the six built-in plugin bundles" width="720" />
  <br />
  <sub><b>Packages</b>: six built-in bundles of MCP servers and skills, each switched on or off as one, with room for 50 of your own</sub>
</p>

35 skills ship built in:

| Bundle | Skills |
| --- | --- |
| Research | DCF model, comps analysis, 3-statement model, model update and check, initiating coverage, earnings preview and analysis, thesis tracker, trade pitch, company profile, competitive analysis, sector overview, impact analysis, catalyst calendar, idea generation, morning note, market watch, deck check, portfolio diagnosis, research conventions |
| Deliverables | Excel, Word, PowerPoint, PDF, HTML report, interactive dashboard, inline widget, chart annotation, UI design |
| Service | Onboarding, workflows, product help |
| Alternative data | X research, web scraping |

Acknowledgement: some research skills are adapted from [anthropics/financial-services-plugins](https://github.com/anthropics/financial-services-plugins).

## Full-stack architecture

<p align="center">
  <img src="https://raw.githubusercontent.com/ginlix-ai/LangAlpha/main/assets/readme/diagrams/architecture.webp" alt="Architecture: web, desktop and chat channels reach a multi-worker FastAPI backend whose run lifecycle drives the agent; the agent works in a sandboxed computer whose files persist to Postgres and object storage, and brokerage and remote MCP calls leave through an egress relay that attaches the credentials" width="880" />
</p>

A turn runs as a background run, independent of the HTTP connection that started it. Events stream over SSE through a per-run Redis stream, so a closed tab or a dropped network loses nothing: the client reconnects and catches up, and finished turns replay from the LangGraph checkpoint. Postgres is the source of truth and Redis is transport, so the backend runs with several workers and any of them can serve the stream, drain the queue or recover an orphaned run. When configured, agent runs trace to LangSmith and the backend exports traces and metrics over OpenTelemetry.

**Files outlive the sandbox.** After each turn, and whenever a computer stops, every workspace folder that changed is snapshotted. The manifest is one Postgres row per path. The bytes go from the sandbox straight to S3-compatible object storage, or stay in Postgres when you run without one. The file browser and downloads keep working while the computer is off, and a recreated sandbox is restored from the snapshot. A Daytona computer left stopped for a week also archives its whole disk to cold storage and resumes from it on the next start.

The **channel gateway** is part of LangAlpha.ai. It carries Slack, Discord, Telegram, Feishu and iMessage conversations into the same chat API the web app uses, and posts automation results to the channel you pick.

### Governed orders

An order moves real money, so it gets its own path. Order tools are pinned to direct JSON calls: one call is one order the system can see, show and stop. A sandbox script could place any number of orders in a single execution, so order tools are never exposed there.

<p align="center">
  <img src="https://raw.githubusercontent.com/ginlix-ai/LangAlpha/main/assets/readme/diagrams/orders.webp" alt="A governed order: the model's order call is recorded and shown to you for approval, the approval mints an execution token, and the egress relay verifies it, claims the single dispatch and sends the order with the stored credential" width="880" />
</p>

- **Consent per connection.** When you connect a brokerage you pick which capability groups it carries. The relay refuses any call outside them, whatever the model asks for.
- **Approval per order.** Live and staged orders wait for you by default and paper orders do not. Each mode is a switch you control.
- **Exactly one execution.** An approval mints a short-lived token bound to that attempt, that tool and a hash of those arguments. A changed argument, a replay or a second call fails at the relay.
- **Broker credentials stay out of the sandbox.** Brokerage OAuth tokens and remote MCP credentials are attached by the relay on the host, so code the agent writes never sees them.
- **A ledger you can read.** Every attempt, approval, rejection and fill lands on the Orders page, and a reconciler settles orders against the broker's own records.

### Security

- **Vault.** Store an API key once and use it from code in any workspace with `from vault import get`. Secrets are encrypted at rest and only the owner can reveal or change them.
- **Leak redaction.** Every tool result is scanned for known secret values before it reaches the model, and matches are replaced with `[REDACTED:NAME]`. Downloads and shared files get the same treatment.
- **Sandboxed execution.** Agent code runs in a Daytona, E2B or Docker sandbox, or as the login user on a machine you add over SSH, and protected-path guards refuse tool calls that reach into system directories.

## Roadmap

- [x] Research harness: data in code, persistent workspaces, agent teams
- [x] LangAlpha.ai and the desktop app
- [x] Brokerage connections with governed orders
- [ ] Agents tuned for crypto and prediction markets
- [ ] Let your own AI agent (ChatGPT, Claude) hand trades to LangAlpha

## Contributing

Issues and pull requests are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md). The repo holds the backend and agent core ([`src/`](src/)), the web app ([`web/`](web/)), the desktop shell ([`desktop/`](desktop/)) and built-in plugins ([`plugins/`](plugins/)). For partnerships, email [contact@ginlix.ai](mailto:contact@ginlix.ai).

<a href="https://star-history.com/#ginlix-ai/langalpha&Date">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=ginlix-ai/langalpha&type=Date&theme=dark" />
    <img alt="Star history" src="https://api.star-history.com/svg?repos=ginlix-ai/langalpha&type=Date" width="600" />
  </picture>
</a>

## Disclaimer

LangAlpha is software, not a financial adviser. Nothing it produces is investment advice or a recommendation to buy or sell any security. Agents act only within the permissions you grant, and you are responsible for every order placed on your accounts. Do your own due diligence.

## License

[Apache 2.0](LICENSE)
>>>>>>> upstream/main
