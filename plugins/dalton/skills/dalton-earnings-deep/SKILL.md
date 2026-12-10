---
name: dalton-earnings-deep
description: "财报后并行产出八节深度点评报告与更新后的 Excel 财务模型，逐条对账财报前瞻预测、校准核心论点支柱并更新管理层指引兑现记录。卖方点评与电话会到齐后需要完整复盘季报并滚动模型与认知时使用；属于完整深度研究工作流。"
command: dalton-earnings-deep
depends_on_skills: [dalton-conventions, dalton-model, run-workflow]
---

# Dalton 财报深度链与八节点评（`dalton-earnings-deep`）

Fund methodology: .agents/skills/dalton-conventions/SKILL.md — read before the first deliverable.
公司认知按 `.agents/skills/dalton-knowledge/SKILL.md` 的读序读（`agent.md` 托管块 → `thesis.md` → `debate.md` → 按需 `drivers.md`、`management.md`、`verdicts.md`、`agenda.md`）；收尾按 `.agents/skills/dalton-agenda/SKILL.md` 的三步。

---

## 独立八节点评模式（用户明确只要八节点评）

用户明确要求“只写八节深度点评报告、不跑完整 workflow”时，不调用 `RunWorkflow`（与 `RunWorkflow` 是否可用、`workflow.enabled` 是否开启无关）：主智能体在当前会话内按下述 Step 2 的四个阶段顺序直接执行，并逐阶段核对产物。其余情况一律走下面的深度链 workflow。

---

## 第一步：加载 Workflow 工具与确认运行模式

1. **必读 `run-workflow`**：执行任何操作前，先用 Read 工具读 `.agents/skills/run-workflow/SKILL.md` 了解 workflow 规范（workflow 启用时，加载本 skill 会自动解锁 `RunWorkflow`）。
2. **深度链 workflow**：
   - **默认（`earnings-deep-update` workflow）**：当由 PS.7 创建的 `tp1` 自动任务触发（T+1 交易日 20:00，此时卖方财报后报告已基本到齐）或用户要求完整财报后更新时，调用 `RunWorkflow(workflow="earnings-deep-update", params={...})`。
   - **Workflow 不可用时**：
     - **`workflow.enabled` 已关闭**（工具列表本来就不会有 `RunWorkflow`）：主智能体按本 skill 下述四个阶段的顺序手动执行，并逐阶段核对产物。成稿和每次修订后，先按 `.agents/skills/dalton-conventions/references/writing.md` §3 通读全文完成跨章节去重。阶段 3 派 `dalton-reviewer` 审稿按三步执行：（1）主智能体先计算草稿的 sha256（`sha256sum drafts/<D>-deep-<quarter>.md` 或等价的 Python `hashlib.sha256`）；（2）把该哈希写进派给 `dalton-reviewer` 的提示词；（3）将返回的 JSON 原样保存（含 `verdict`〔审稿结论：`pass` 通过 / `revise` 需修订 / `block` 不得发布〕/ `summary` / `items` 逐项覆盖 1–9 项检查 / `must_fix`〔必改项〕/ `nice_to_have`〔可选改进项〕，若有 `files` 随回复保存，审稿人不回填任何哈希）到 `research/<D>-deep-<quarter>/review.json`，保存时把第（1）步算出的被审草稿 sha256 写入该 JSON 的 `draft_sha256` 字段（多轮复审时保存最后一轮；改稿后必须重新计算哈希、重新审稿并覆盖）。收尾调用 `dalton_check_done(workflow="earnings-deep-update", params={"ticker": "<TICKER>", "quarter": "<quarter>", "workspace_dir": "<当前工作区路径>", "release_date": "<D>", "model_path": "<模型路径或 null>", "manual": true})`（不传 `run_id`；`model_path` 原样沿用启动时的取值，如 `"model/<TICKER>-model-v01.xlsx"` 或 `null`），审稿据此文件核对。语言审查两轮（按顺序执行，与 workflow 相同；完整细则见 `.agents/skills/dalton-language/SKILL.md`）：成稿后先调用 `check_language(draft_path=<草稿>, round=1)` 并按 `<草稿>.language.md` 清单修改（只改语言，不动事实、数字、术语、引用编号与判断强度），再派 `dalton-reviewer` 首次审稿；修订循环结束、终稿内容定稿后调用 `check_language(round=2)` 按清单完成终稿语言修改，草稿有改动就再调用一次 `check_language(round=2)` 对终稿复核，然后做最后一次审稿（pass 的 JSON 存 review.json）与 `check_draft`；第一次审稿就 pass 时：第 2 轮照常执行；改了稿就补一次终稿审稿（pass 的 JSON 覆盖存 review.json），哈希未变则无需重审。本次产出中其他给人读的 .md 笔记（research/ 支线、背景、快讯、异动、公告点评、专题章节等）同样各审两轮：第 1 轮审完按清单改，第 2 轮复核，改过就再跑一次 round=2 确认；json/xlsx 等机器文件、bg_data/、data/、lenses_work/、model_dump/、知识层渲染文件与 .audit/.annotated/.language 附属文件免审。
     - **否则**（`workflow.enabled` 未关闭）：`RunWorkflow` 不在工具列表时，先用 **Read 工具**（不要用 Bash `cat`）读 `.agents/skills/run-workflow/SKILL.md` 后重试；仍没有就停下，告诉 PM「RunWorkflow 不可用」，不要自行手动派发 Task 子智能体代跑。

---

## 开始前：检查未完成的 run（中断续跑）

- 读 `research/<D>-deep-<quarter>/.progress.json`（`model_path` 非空，本次更新模型的运行）或 `research/<D>-deep-<quarter>/.progress.no-model.json`（`model_path` 为 `null` 的运行：没有模型，或传了 `current_model_path`〔已含本季实际值的本方模型路径〕），以及 `research/` 下其他 `*/.progress.json`、`*/.progress.no-model.json`，看是否有本 workflow 的 `status` 不是终态（`completed`/`failed`/`cancelled`）的 run。
- 有未完成的 run 时不要新开 run：用**原参数**调用 `RunWorkflow(workflow="earnings-deep-update", params={...原参数..., "progress_path": "research/<D>-deep-<quarter>/.progress.json"}, resume="<对应进度文件里的 run_id>")` 续跑（`model_path` 非空读 `.progress.json`，`model_path` 为 `null` 读 `.progress.no-model.json`）；label、prompt 哈希与产物哈希都一致的已完派发会直接复用，不重复派子任务。若前一次 run 因审稿 `block` 等原因提前停止，补齐问题后同样用**原参数**加 `resume` 重跑（workflow 返回值里已提供 `resume_hint`）；若返回值标明 `handoff_to_pm=true`（单次运行终审满 3 轮仍未通过），**不要再续跑**，读取 `research/<D>-deep-<quarter>/review-open-items.md` 向用户报告剩余问题。
- 全新启动时也在 `params` 里带上 `"progress_path": "research/<D>-deep-<quarter>/.progress.json"`（`model_path` 为 `null` 的运行由宿主自动隔离写入 `research/<D>-deep-<quarter>/.progress.no-model.json`），让中断后的 run 可被发现与续跑。

## Step 1：组装参数并启动 `earnings-deep-update` Workflow

在公司工作区收集以下参数后调用 `RunWorkflow(workflow="earnings-deep-update", params=...)`：

| 参数名 | 含义与取值规则 |
|---|---|
| `ticker` | 股票代码（如 `"META"`、`"NVDA"`） |
| `company` | 公司名称（如 `"Meta Platforms"`） |
| `quarter` | 公司财季标签（如 `"FY26Q3"`，与 filing、电话会及快讯一致） |
| `workspace_dir` | 当前公司工作区目录路径（如 `"."` 或工作区绝对/相对路径） |
| `release_date` | 官方财报发布日期 `YYYY-MM-DD`（如 `"2026-10-28"`） |
| `model_path` | 启动前按 `.agents/skills/dalton-model/SKILL.md` 第 1 步确定原模型：优先用用户本次上传或指定的模型文件（如 `sources/` 下的文件），其次取 `data/models.json` 中 `current`（当前版本）对应的已登记路径（如 `"model/<TICKER>-model-v01.xlsx"`）；`model/` 与 `models/` 并存或有多份文件时，按第 1 步核对内容与交付记录，无法判断时询问用户。**尚无模型时传 `null`**（workflow 跳过模型更新支线，仅执行点评、对账与校准，并在 `agenda_ops`〔随事件结论一起写入的议程操作〕里写一条「【模型】补建模型，含 <quarter> 实际值」）。模型已含本季实际值时也传 `null`，改传 `current_model_path`（见下一行） |
| `current_model_path` | 可选。启动前运行 `python3 .agents/skills/dalton-model/scripts/model_status.py --workspace-dir . --latest-disclosed <quarter>`：返回 `has_model`（是否有可读的登记模型）为 `true`、`lagging`（模型实际值是否落后于最新已披露季度）为 `false` 时，模型已含本季实际值（例如之前某次运行已完成业绩后更新）。此时传该模型的登记路径（即返回的 `path`），`model_path` 传 `null`；workflow 跳过模型更新，只读引用这份模型写点评、对账与校准。其他情况省略。两者都传时以 `model_path` 为准，本次照常更新模型 |
| `preview_predictions` | 前瞻预测文件路径（如 `"research/2026-10-23-preview-FY26Q3/predictions.json"`）；若本次财报前无前瞻预测文件，传 `null` |
| `progress_path` | 固定传 `"research/<D>-deep-<quarter>/.progress.json"`（`<D>` 即 `release_date`；`model_path` 为 `null` 的运行由宿主自动隔离落盘为同目录 `.progress.no-model.json`），让中断后的 run 可被发现与续跑 |
| `sector_overlay` | 若标的属于半导体/硬件行业（NVDA、AVGO、AMD、MRVL、TSM、ASML、MU、QCOM、ARM、INTC、TXN、LRCX、AMAT、KLAC、ADI、ON、MCHP、SMCI、ANET、CRDO、ALAB 等），传 `"hardware"` 以叠加 [`references/hardware-overlay.md`](references/hardware-overlay.md)；其他行业传 `null` |

---

## Step 2：四阶段执行内容（Workflow 内部支线 / 独立回退顺序）

> 以下阶段由 `earnings-deep-update` workflow 执行。仅当 `workflow.enabled` 已关闭，或处于上面的独立八节点评模式时，才由主智能体按这些阶段手动执行。

### 阶段 1：八节深度点评 ∥ 模型更新（并行）

1. **支线 A —— 八节深度点评（必跑）**：
   - 严格按 [`references/eight-sections.md`](references/eight-sections.md)（硬件股叠加 [`references/hardware-overlay.md`](references/hardware-overlay.md)）与 [`templates/deep.md`](templates/deep.md) 撰写中文深度报告至 `drafts/<D>-deep-<quarter>.md`（首个二级标题为「`## 摘要`」，后接「`## 业绩与指引`」「`## 投资逻辑的验证`」「`## 赔率与行动`」「`## 跟踪`」、按需「`## 附注`」及文末单一「`## 引用`」；改判条件只在「`## 跟踪`」完整列一次，「`## 赔率与行动`」和「`## 摘要`」只写当前结论与决定行动的那一个条件，摘要第四段写“接下来盯哪一两件事”时不再附带下行风险清单；成稿和每次修订后通读全文，同一缺口、同一限定、同一改判条件只保留最合适的一处）。
   - **价格反应与真实 52 周高低**：必须运行 `scripts/price_reaction.py` 获取盘后、次日、一周的绝对涨跌与相对 `QQQ`、`SPY`、板块 ETF（硬件股必加 `SOXX`/`SMH`）的超额表现，以及基于**真实 252 个交易日**的 52 周高低位置：
     ```bash
     python3 .agents/skills/dalton-earnings-deep/scripts/price_reaction.py \
       --ticker META --release-date 2026-10-28 --timing AMC \
       --benchmarks QQQ,SPY --sector-etf XLC --markdown
     ```
   - **卖方与独立研究窗口**：检索发布时刻至发布后 3 个交易日内的<!-- DALTON_CAP:alphaengine|sales_notes|tmtb|funda_ai --> AlphaEngine 卖方报告、FUNDA AI（`dalton_funda_ai`）与 TMTB（`dalton_tmtb`）点评，以及 `[T0, T0+24h)` 的销售台笔记（`dalton_sales_notes`）<!-- DALTON_CAP_ELSE -->公开卖方点评、机构观点汇总与权威财经报道（使用 `WebSearch` 与公开财报解读渠道）<!-- /DALTON_CAP -->。
<!-- DALTON_CAP:batch4_connectors -->   - **证据层级与四类信息标注**：美股遵守 `10-Q/10-K > 8-K EX-99.1 > 新闻稿 > 演示稿 > 电话会` 优先级；港股与 A 股<!-- DALTON_CAP:cn_hk -->通过 `dalton_cnhk.filings(ticker=CODE_5_OR_6, start=..., end=..., limit=20)` 调取法定定期报告与业绩公告（港股未覆盖时用 `WebSearch` 查披露易 `site:hkexnews.hk` 原文链接），`dalton_cnhk.ask` 平台财务表仅作二手初值，核心数字一律回公告核实<!-- DALTON_CAP_ELSE -->通过 `WebSearch` 检索港交所披露易（`site:hkexnews.hk`）、巨潮资讯或交易所官网法定定期报告与业绩公告原文核实核心数字<!-- /DALTON_CAP -->，并核对复权、分红、拆股与交易/报表币种；只在电话会口头提及、未写入公告的指引在正文用自然中文说明（如“管理层在电话会上口头表示，未写入公告”）；所有内容严格区分 **事实 / 管理层指引 / 市场预期 / 研究判断**（完整细则见 `.agents/skills/dalton-conventions/references/evidence-and-sources.md` §1.1、§4、§12）。
<!-- DALTON_CAP_ELSE -->   - **证据层级与四类信息标注**：美股遵守 `10-Q/10-K > 8-K EX-99.1 > 新闻稿 > 演示稿 > 电话会` 优先级；港股与 A 股<!-- DALTON_CAP:researchdata_bridge -->通过 `researchdata.finance(route="cn-hk", operation="filings", ticker=CODE_5_OR_6, start=..., end=..., limit=20)` 调取法定定期报告与业绩公告（港股未覆盖时用 `WebSearch` 查披露易 `site:hkexnews.hk` 原文链接），`operation="ask"` 平台财务表仅作二手初值，核心数字一律回公告核实<!-- DALTON_CAP_ELSE -->通过 `WebSearch` 检索港交所披露易（`site:hkexnews.hk`）、巨潮资讯或交易所官网法定定期报告与业绩公告原文核实核心数字<!-- /DALTON_CAP -->，并核对复权、分红、拆股与交易/报表币种；只在电话会口头提及、未写入公告的指引在正文用自然中文说明（如“管理层在电话会上口头表示，未写入公告”）；所有内容严格区分 **事实 / 管理层指引 / 市场预期 / 研究判断**（完整细则见 `.agents/skills/dalton-conventions/references/evidence-and-sources.md` §1.1、§4、§12）。
<!-- /DALTON_CAP -->
2. **支线 B —— Excel 模型更新（`model_path` 非空时运行）**：
   - 调用共享建模流水线（`dalton-model` 规范与 `rollforward.md`、`sanity-check.md`）：先运行 `model_fingerprint.py` 提取起点模型指纹并输出财报披露行项与模型行项的映射表到 `research/<D>-deep-<quarter>/mapping.md`。
   - 保持原件与历史版本只读，按单公司递增 `vNN` 或行业整本沿原文件名递增版本的规则，通过 `model_edit.py apply` 受控原地编辑当季实际值与远期驱动假设（落盘前先恢复母本缓存，再在临时副本用 LibreOffice 复算并仅合并非错误值），更新变更记录（`README & Changelog` 或原表既有 `Change Log`）。
   - 先独立完成本方预测，再用 `model_consensus.py write-snapshot` 与 `diff` 在免语言审查目录 `research/<D>-deep-<quarter>/model_dump/` 生成一致预期差异表 `consensus-diff.md/.json`（超阈值项拆源复核一次并写明理由）。
   - 首查运行 `python3 .agents/skills/dalton-model/scripts/model_check.py check --workspace . --ticker <TICKER> --research-dir research/<D>-deep-<quarter> --candidate <当前候选路径> --baseline <起点模型> --fingerprint research/<D>-deep-<quarter>/model_dump/<TICKER>-fingerprint.json --coord-map research/<D>-deep-<quarter>/model_dump/coord_map.json --workflow earnings-deep-update --mode update --fix-round 0` 只检查本轮改动范围，输出 `model_dump/model-check.md`、`model_dump/model-verification.json` 与（存在未决项时）`model_dump/remaining-issues.md`；仅「本轮可修」条目交回建模方修改（最多两轮），每轮修改后用同一组完整参数执行复查（递增 `--fix-round`）：`python3 .agents/skills/dalton-model/scripts/model_check.py check --workspace . --ticker <TICKER> --research-dir research/<D>-deep-<quarter> --candidate <当前候选路径> --baseline <起点模型> --fingerprint research/<D>-deep-<quarter>/model_dump/<TICKER>-fingerprint.json --coord-map research/<D>-deep-<quarter>/model_dump/coord_map.json --workflow earnings-deep-update --mode update --fix-round <1|2>`；若检查、复算或变动拆解超时，运行 `python3 .agents/skills/dalton-model/scripts/model_check.py write-ledger --workspace . --ticker <TICKER> --research-dir research/<D>-deep-<quarter> --candidate <当前候选路径> --baseline <起点模型> --kind modeling --failed-stages <失败阶段列表，如 check,consensus> --workflow earnings-deep-update --mode update` 写入降级账本并以「带问题交付」继续推进（手动路径省略 `--run-id`）。
   - 流水线同时生成模型预测对账 `research/<D>-deep-<quarter>/model_dump/forecast-vs-actual.json/.md`：上一版模型对本季的预测、上一版建模时的一致预期与本季实际值逐项对照（手动路径运行 `python3 .agents/skills/dalton-model/scripts/model_forecast_check.py check --workspace-dir . --baseline <起点模型> --model <当前候选路径> --period <quarter> --research-dir research/<D>-deep-<quarter>`；返回 `skipped`（跳过：没有上一版登记、没有本轮实际值记录或没有可比单元格）时照常继续）。
   - 输出新旧版本每股收益（`EPS`）变动拆解（`EPS walk`）与估值对比至 `research/<D>-deep-<quarter>/model-delta.md`（已生成的 `mapping.md` 与 `model-delta.md` 照常执行两轮语言审查，`model_dump/` 下机器报告免语言审查）。

### 阶段 2：前瞻对账与 Thesis 财报后校准

严格按 [`references/calibration.md`](references/calibration.md) 产出校准与对账内部文件（逐条表格留在内部文件），并将 `reconcile.md`、`thesis-calibration.md`、`management-delta.md` 的结论各用一两句话写进 `drafts/<D>-deep-<quarter>.md` 正文的「`## 投资逻辑的验证`」节：

1. **前瞻逐条对账（`reconcile.md` 与 `reconcile.json`）**：
   - 运行 `scripts/reconcile.py` 对 `predictions.json` 的全部条目逐条比对实际结果：
     ```bash
     python3 .agents/skills/dalton-earnings-deep/scripts/reconcile.py \
       --predictions research/<preview_dir>/predictions.json \
       --actuals research/<D>-deep-<quarter>/actuals.json \
       --output research/<D>-deep-<quarter>/reconcile.md
     ```
   - 每条预测明确判定 **`对` / `错` / `部分`**，凡判为“错”或“部分”的写明具体错因（`数据错` / `模型错` / `判断错` / `意外事件`）并生成 `lessons` 候选；同时将错判与部分命中的计数写入 `research/<D>-deep-<quarter>/reconcile.json`（格式为 `{"wrong": <错的条数>, "partial": <部分的条数>}`）。若本次财报前无 `predictions.json`，在 `reconcile.md` 与报告正文中说明“本次财报前未锁定前瞻预测，跳过前瞻对账”（正文不写 `predictions.json` 文件名），并将 `research/<D>-deep-<quarter>/reconcile.json` 写为 `{"wrong": 0, "partial": 0}`。
2. **Thesis 财报后校准（`thesis-calibration.md`）**：
   - 按 `references/calibration.md` 第二节（财报后校准规则），先拆解盈利质量（税率/回购/一次性项目带来的每股收益〔EPS〕超预期〔beat〕本身不得作为经营支柱的 `confirming`〔验证〕证据，各支柱仍按各自经营指标与阈值独立判断），再对 `thesis.md` 每个支柱给出信号词与状态词（JSON 分别填该节第 2 条规定的 10 个、8 个枚举之一；逐条校准表留在 `thesis-calibration.md`，报告正文结论句用知识层渲染的中文写信号词与状态词，不写 `P1` 编号或英文枚举），并逐一排查五种漂移模式（有/无）。
3. **管理层指引兑现记录更新（`management-delta.md`）**：
   - 对比本季实际表现与上一季给出的官方指引中点/区间，记录偏差幅度与方向，判断管理层指引保守/激进风格是否延续。
4. **模型预测对账**：当启动时 `model_path` 非空且本次更新了模型，同时 `model_dump/forecast-vs-actual.json` 存在、其 `new_model` 为本次新模型且 `new_model_sha256` 等于终态账本 `model_dump/model-verification.json` 的 `final_model_sha256` 时执行：在 `model_dump/forecast-vs-actual.md` 表格的「错因」一列补填偏差较大项的原因（数据错、模型错、判断错、意外事件），把偏差较大项生成 `lessons`（经验教训）候选，并在「`## 投资逻辑的验证`」节用一两句话写结论，例如「上一版模型对本季收入的预测比一致预期更接近实际，经营利润率高估了 1.2 个百分点，主要因为……」。

### 阶段 3：草稿期审稿与生成 `knowledge-revision.json`

1. **草稿期审稿（`dalton-reviewer`）**：审阅 `drafts/<D>-deep-<quarter>.md` 及 `research/<D>-deep-<quarter>/` 下的对账与校准文件（核查超预期/低于预期〔beat/miss〕口径、摘要与各节是否有独立判断、核心论点〔thesis〕信号是否被股价涨跌替代、对账是否诚实面对错判、正文「投资逻辑的验证」节是否已各用一两句话准确写入 reconcile.md、thesis-calibration.md、management-delta.md 的结论〔逐条表格留在内部文件〕，以及“`## 引用` 节存在且每个 `[引用N]` 都能在其中找到”）。手动路径下先计算被审草稿的 `sha256` 写进审稿提示词（审稿人不回填任何哈希），将返回的 JSON 原样保存（含 `verdict` / `summary` / `items` 逐项覆盖 1–9 项检查 / `must_fix` / `nice_to_have`，若有 `files` 随回复保存）为 `research/<D>-deep-<quarter>/review.json`，并把这个被审草稿的 `sha256` 写入其 `draft_sha256` 字段；改稿后重新计算哈希、重新审稿并覆盖该文件。修订时若需联动改动模型，统一经由共享报告改模入口（`model_edit.py` 按版本链另存下一版并保缓存复算、`model_consensus.py diff` 刷新差异表、`python3 .agents/skills/dalton-model/scripts/model_check.py check --workspace . --ticker <TICKER> --research-dir research/<D>-deep-<quarter> --candidate <新候选路径> --baseline <上一版本路径> --fingerprint research/<D>-deep-<quarter>/model_dump/<TICKER>-rev-fingerprint.json --coord-map research/<D>-deep-<quarter>/model_dump/coord_map.json --workflow earnings-deep-update --mode update --kind report_revision --append-revision` 单遍检查并在账本追加 `report_revision` 轮次；超时则运行 `python3 .agents/skills/dalton-model/scripts/model_check.py write-ledger --workspace . --ticker <TICKER> --research-dir research/<D>-deep-<quarter> --candidate <当前候选路径> --baseline <上一版本路径> --kind report_revision --failed-stages <失败阶段列表，如 report_revision> --workflow earnings-deep-update --mode update` 补写降级账本），同步更新 `research/<D>-deep-<quarter>/model-delta.md`（若已生成）与草稿中的模型引用及受影响数字，重新计算草稿哈希并送审，再生成 `knowledge-revision.json`。
2. **生成知识层修订草案**：汇总全部产出与审稿意见，按 PK.2 Schema 生成 `research/<D>-deep-<quarter>/knowledge-revision.json`。

---

## Step 3：主智能体收尾 —— 知识层落库、终判与推送（必做）

Workflow 结束后（或独立模式完成后），由当前主智能体读取 `research/<D>-deep-<quarter>/knowledge-revision.json`，执行以下收尾动作（深度链通常在无人值守自动运行，**只修改知识层工作版本，不动 `thesis.official`**）：

1. **调用 `knowledge_update` 逐项更新知识层**：
   - `doc="thesis"`：先写证据台账再定稿——更新各支柱信号、状态与新证据行（每条 `evidence` 必填 `figures` 数组，每项含 `metric`〔中文或英文指标名〕、`value`、`unit`〔枚举值 `"USD"` / `"USD_mn"` / `"USD_bn"` / `"HKD"` / `"HKD_mn"` / `"HKD_bn"` / `"CNY"` / `"CNY_mn"` / `"CNY_bn"` / `"CNY_100mn"` / `"pct"` / `"bp"` / `"x"` / `"count"` / `"count_mn"` / `"per_share"` / `"other"`，百分比用 `"pct"`〕、`period`、`label`〔仅限 `"reported"` / `"company_guidance"` / `"consensus"` / `"estimate"` / `"assumption"` / `"research_judgement"`〕，且 `source.ref` 指向一手文件或 `prov`，严禁指向本次草稿；完整细则见 `.agents/skills/dalton-knowledge/SKILL.md` §3 第 4 条与 `.agents/skills/dalton-knowledge/references/structured-write-example.md`；若草稿期审稿缺席 `review_done == false`，非 `NO_CHANGE` 结论注明“待审”，暂不直接下调核心支柱状态）；
   - `doc="debate"`：更新本次财报验证后的多空分歧状态；
   - `doc="drivers"`：追加当季核心财务与经营 KPI 最新实际读数；
   - `doc="management"`：补填 `guidance_history[].actual` 与 `outcome`；若连续两季同类指标同向偏差，更新 `guidance_style` / `credibility_notes`；
   - `doc="lessons"`：将前瞻对账中“错/部分”条目的错因与适用边界追加为经验教训；
   - `doc="models"`：按启动时的 `model_path` 分两种情况。
     - 启动时 `model_path` 非空：读终态账本 `research/<D>-deep-<quarter>/model_dump/model-verification.json`。它指向的新模型文件可读（`pass` 或 `delivered_with_open_issues`）时，按 `.agents/skills/dalton-model/SKILL.md` 先调用 `knowledge_read(doc="models")` 取 `latest_version_no`，再调用 `knowledge_update(doc="models", ...)` 登记最终模型路径、`created_at`、`reason`、`recalculated` 与关键输出单元格（`key_outputs`），并将 `current` 指向新版本。若 `model_dump/forecast-vs-actual.json` 存在，其 `period`、`prior_path`、`new_model` 分别对应本季、起点模型和本次登记的模型路径，且 `prior_sha256`、`new_model_sha256` 分别等于终态账本中的 `baseline_sha256`、`final_model_sha256`，则把文件中的 `prior_forecast_check`（上一版预测对账记录）原样写入新版本记录；未全部匹配时省略该字段。若模型终态为「带问题交付」，在回复顶部原样附上 `model_dump/remaining-issues.md` 的内容。未产出可读的新模型文件时，在修订说明中写明“模型未更新”，并在 `agenda_ops` 中排入人工跟进待办。
     - 启动时 `model_path` 为 `null`：跳过终态账本读取（目录里留有旧账本也跳过）与 `models` 登记，直接按 `knowledge-revision.json` 的 `agenda_ops` 落库：没有模型时其中有一条「【模型】补建模型，含 <quarter> 实际值」（议程已有同一季度的这条待办时沿用那一条）；传了 `current_model_path` 时没有模型待办。
2. **调用 `knowledge_append_verdict` 写入事件五词终判与议程**：
   - 写入财报终判（`NO_CHANGE` / `THESIS_STRENGTHENED` / `THESIS_WEAKENED` / `THESIS_BROKEN` / `NEW_THESIS`，`trigger.kind="earnings"`，`trigger.ref` 填 `tp1` 信号 id 或 `"manual"`）；
   - 在 `agenda_ops` 中读取工作区 `data/agenda.json` 既有验证项 ID，仅对本季已有明确证据的 `next_validations` / `open_questions` 按 ID 结案、跨季或本季尚无法验证的条目保持未结案并按需改期，并写入下一季需要跟踪验证的新事项（工作流与手动路径共用此条）；
   - **重大异常升级（PM Escalation）**：若终判为 `THESIS_BROKEN` 或任一核心支柱状态变为 `impaired` / `broken`，必须立即通过通知渠道推送 PM，并在 `agenda_ops` 中写入一条 `pm_handoffs`（PK.14）。
3. **数字核验（`check_draft`）与推送稿审查**：
   - 末尾合并为单一 `## 引用` 节：按 `.agents/skills/dalton-conventions/references/writing.md` §6 核对报告末尾 `## 引用` 表，确认表存在且每个 `[引用N]` 都能在表里找到；
   - 调用 `check_draft` 生成数字核验报告 `drafts/<D>-deep-<quarter>.audit.md`；
   - **推送稿两轮语言审查与原样回复**：写作前先读 `.agents/skills/dalton-conventions/SKILL.md` §8 并按其执行（个人推送卡片写作要求与用词对照表，其中 `## 结论` 用一两句话说清深度复盘的核心变化及对我们看法与三档目标价的影响），将推送正文写入 `research/push/<D>-earnings-deep-<quarter>.md` 并完成两轮 `check_language`，最后回复与该推送稿逐字相同。
4. **汇报完成前必须过完成契约（`dalton_check_done`）**：
   - 调用 `dalton_check_done(workflow="earnings-deep-update", run_id=<`model_path` 非空取 research/<D>-deep-<quarter>/.progress.json 里的 run_id；`model_path` 为 `null` 取 research/<D>-deep-<quarter>/.progress.no-model.json 里的 run_id>, params={"ticker": "<TICKER>", "quarter": "<quarter>", "workspace_dir": "<当前工作区路径>", "release_date": "<D>", "model_path": "<模型路径或 null>"})`（`model_path` 原样沿用启动时的取值，如 `"model/<TICKER>-model-v01.xlsx"` 或 `null`）；
   - 走手动降级路径（`workflow.enabled` 已关闭、没有 run）时不传 `run_id`，调用 `dalton_check_done(workflow="earnings-deep-update", params={"ticker": "<TICKER>", "quarter": "<quarter>", "workspace_dir": "<当前工作区路径>", "release_date": "<D>", "model_path": "<模型路径或 null>", "manual": true})`（`model_path` 原样沿用启动时的取值），审稿结论按 `research/<D>-deep-<quarter>/review.json` 核对；
   - `done=false` 时按 `missing` 先补齐再查（缺文件补文件、知识层缺 source=tool 新版本就 `knowledge_update`、check_draft 用了旧草稿就对最终稿重跑），补不了的缺项只能汇报"未完成"并列出缺项与原因，不得汇报"完成"。
5. **发布/推送（完成契约通过后）**：
   - 当 PM 要求正式发布时，调用 `publish_report(draft_path="drafts/<D>-deep-<quarter>.md", title="<公司名>（<TICKER>）<quarter> 财报深度点评", kind="earnings_review", slug="<ticker-lower>-deep-<quarter-lower>-<D>", attachments=[{"path": "<模型路径>", "role": "model"}])`（按启动参数取模型路径：`model_path` 非空时用本次登记的新版本 `model/<TICKER>-model-v<NN>.xlsx`；`model_path` 为 `null` 而传了 `current_model_path` 时用这份当前模型；两者都没有时 `attachments` 传 `[]`）；
   - 将深度报告核心结论、前瞻对账得分、模型变动及 thesis 校准摘要推送给 PM。
