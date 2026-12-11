---
name: dalton-model
description: "建立或维护公司财务模型（Excel）：在用户模型上滚动更新或按基金标准格式新建，并对照一致预期（consensus）。用户要求建模型、更新模型、加季度、改预测、核对模型、对比一致预期时使用。"
command: dalton-model
depends_on_skills: [dalton-conventions]
supersedes_upstream: [3-statements, model-update]
---

# 公司财务建模（`dalton-model`）

Fund methodology: .agents/skills/dalton-conventions/SKILL.md — read before the first deliverable.

每家公司的指标、正负号习惯、财年和业务结构各有不同：下面给出标准做法和示例，遇到差异时按公司实际调整，并在 `README & Changelog` 工作表（下称「变更记录」；已有变更记录表保持原位，原工作簿缺表时新建在工作簿末尾，内置默认模板沿用模板位置）写明原因。与基金通用标准 `.agents/skills/dalton-conventions/references/model-standards.md` 的分工：维护原模型时，期间跨度、表头和最右备注列沿用原模型；新建模型时，基于内置默认模板 `.agents/skills/dalton-model/assets/default_model_template.xlsx` 与 `.agents/skills/dalton-model/references/format-spec.md` 搭建，历史覆盖跨度、空值留空和一手披露取数按 `model-standards.md` 执行。

## 一、必须做到的建模约定

1. **预测期金额全部由公式算出。** 收入、成本、费用、利润等金额行在预测期使用公式，例如 `=GMV（商品交易总额）× take rate（货币化率）`、`=去年同期×(1+增速)`、`=收入×利润率`、`=各分部之和`。
   - 调整**预测数值**：修改驱动假设格（增速、take rate、利润率、费用率、税率），由公式重新算出结果。
   - 调整**建模方法**（重新分部、补一条勾稽关系、换一个驱动）：修改公式结构并在变更记录写明原因。
   - 管理层直接给出金额指引（例如明年 CapEx〔资本开支〕指引 100 亿）：在对应区块或表下方单设输入格填入该金额（套驱动假设格式，在最右备注列写明来源），预测行用公式引用该输入格。
   - 原模型中原先为公式的预测行，更新后保持为公式。
2. **预测期间跨度与季度汇总年度列规则。**
   - 预测跨度：季度预测逐季覆盖本财年剩余季度及下一完整财年全部四个季度（如当前 `FY26` 覆盖至 `4Q27E`）；年度预测在下一财年之后再覆盖至少两个完整财年（如 `2026E–2028E`），单向向后扩展并完整保留原模型历史列。
   - 同表已有对应四财季列的年度列全部由公式算出，驱动假设放在预测季度列和无季度拆分的远期年度列：
     - 流量（收入、成本、利润、现金流）：四个季度相加（年中发生分部口径重述的过渡财年，集团合并层年度流量同样直接汇总同表四个季度合并格，如 `=SUM(AW15:AZ15)`，引用同一行的四个实际季度合并格）；
     - 时点余额（现金、债务、期末股本）：取财年最后一个季度；
     - 比率（增速、利润率、take rate、占比）：用本年度列的分子和分母重新计算；
     - 年度 EPS（每股收益）：年度利润 ÷ 年度加权平均稀释股数（与公司披露口径一致）；
     - 用户数、活跃商家等 KPI（关键经营指标）：按公司披露口径计算（第四季度期末数、四季度均值或披露的年度去重数）。
3. **先独立建模，再对照一致预期。**
   - 先依据一手财报、管理层指引与研究判断独立设定分部和费用驱动假设，由公式算出本方预测。
   - 外部一致预期与卖方预测可以写入工作簿单独标注的参考快照区（如 `vs Consensus` 市场快照列），本方预测公式保持独立，与外部快照区隔离。
   - 本方预测与一致预期差距较大（默认总收入 `±5%`、利润与稀释 EPS `±10%`，近盈亏平衡改按利润率 `±150bp`）时，拆到分部、驱动假设、费用、利息和股本查明原因：发现自身假设遗漏或口径有误时，返回调整驱动假设并重算；有可核实研究依据支撑时，保留判断并在对照表与变更记录写明一句具体理由。
4. **原模型保持只读，按版本链递增保存。**
   - 用户提供了原模型或工作区已有模型时，在原模型基础上原地维护，原件保持只读，修改版另存至 `model/`：
     - 单公司模型命名为 `model/<TICKER>-model-v<NN>.xlsx`（首次为 `v01`，后续取最大版本号加一）；
     - 多公司行业整本模型保留整本结构，沿用原文件名格式递增版本号或日期（如 `model/China_Ecommerce_v03.xlsx` → `model/China_Ecommerce_v04.xlsx`），一轮只更新目标公司所属工作表与变更记录，保持其他公司工作表原样；
     - 从多公司整本拆出单家模型时，另存为 `model/<TICKER>-model-v<NN>.xlsx`，保留目标公司对应工作表与变更记录；执行首查与复查时传入整本基线并补充 `--extract-single`（目标即 `--ticker`），归属其他公司的被移除工作表汇总成一条说明，保留工作表照常检查。

## 二、标准执行流程（`company-model` 工作流）

单次建模或滚动更新默认通过 `company-model` 工作流执行，串联「准备与基线指纹 → 受控原地编辑与一致预期对照 → 本轮范围检查与最多两轮修改 → 终态账本与交付」。

### 启动前准备

1. **解锁 `RunWorkflow`**：先用 Read 工具读取 `.agents/skills/run-workflow/SKILL.md`。
2. **确认参数与断点续跑**：
   - 检查 `research/<as_of>-model-<TICKER>/.progress.json`，若存在未结束的运行记录，用原参数加 `resume="<.progress.json 里的 run_id>"` 续跑。
   - 全新启动时调用 `RunWorkflow(workflow="company-model", params={...})`，参数如下：

| 参数名 | 说明 |
|---|---|
| `ticker` | 本轮唯一目标公司股票代码（如 `"PDD"`、`"JD"`、`"META"`），必填 |
| `company` | 公司名称（可选） |
| `workspace_dir` | 当前工作区路径（一般传 `"."`），必填 |
| `as_of` | 基准日期 `YYYY-MM-DD`（如 `"2026-11-27"`），必填 |
| `progress_path` | 固定传 `"research/{as_of}-model-{ticker}/.progress.json"`，启动必填，供账本写入 `run_id` 与断点续跑 |
| `mode` | 可选：`"auto"`（默认，有起点模型则更新，无则新建）、`"build"` 或 `"update"` |
| `model_path` | 可选：起点模型路径；行业工作区维护多公司整本时必传本工作区整本路径，单公司也可指定上传或已登记文件 |
| `expected_baseline_sha256` | 可选：多公司整本按家串行更新时，传入上一家完成后的 64 位 `SHA-256` |
| `consensus_thresholds` | 可选：按公司特征调整的一致预期差异阈值 |

3. **多公司行业整本串行更新**：在行业工作区需要更新多家公司时，按一家公司一轮串行调用 `company-model`；前一家完成后，将返回的 `candidate_path` 与 `model_sha256` 传给下一轮的 `model_path` 与 `expected_baseline_sha256`，逐家累进整本版本号。

### 阶段说明与脚本工具（工作流内部与手动降级共用）

1. **确定起点与提取指纹**：
   - 优先采用用户本次指定或上传的文件，其次取 `data/models.json` 中 `current` 对应的已登记路径；`model/` 与 `models/` 并存时先比对 `SHA-256`，一致则以 `model/` 为准，不同时按内容与交付记录确认。
   - 运行 `python3 .agents/skills/dalton-model/scripts/model_fingerprint.py <起点模型或默认模板> --ticker <TICKER> --out research/<as_of>-model-<TICKER>/model_dump/<TICKER>-fingerprint.json` 提取基线指纹、行项类型映射与样式画像。
   - 收集一手财报、历次指引与市场一致预期原始数据（落盘 `data/consensus/<YYYY-MM-DD_HHMM>.json`），再按 `references/sanity-check.md` §1 换成写明期间与量级的比对文件 `data/consensus/<YYYY-MM-DD_HHMM>_items.json`，下文的 `<consensus_items.json>` 指这个文件。
2. **先用自动填充，再受控原地编辑与母本缓存保护**：
   - 读取 `.agents/skills/dalton-model/references/forecast-rules.md`、`rollforward.md` 与 `format-spec.md`。
   - **可选自动填充准备**（仅作辅助；缺少披露文件、任一步失败、尚无已确认映射或用户指定手工时，直接转下方「无预填或预填失败」分支，全程自动衔接）：将当期一手披露文件（定期报告、业绩新闻稿或公告）存入 `data/filings/<TICKER>/<期间>/`（若只有 PDF〔便携式文档格式〕文件，先转为保留表格结构的 Markdown 或 HTML 存入该目录，或在 `snapshot` 命令中用 `--table <文件路径>` 显式传入），再依次运行 `python3 .agents/skills/dalton-model/scripts/model_actuals_autofill.py` 的 `snapshot`（输出快照 `data/actuals/<TICKER>/<期间>.snapshot.json`）、`map`（生成或复核行项映射 `data/actuals/<TICKER>/mapping.json` 并推断工作表单位）与 `plan`（只读输出预填计划 `<R>/model_dump/actuals_plan.json` 与填充报告 `<R>/model_dump/actuals-fill-report.md`）。新建模型先搭好结构，再按需对候选模型增量回填历史实际值。
   - 首次落盘前先运行 `python3 .agents/skills/dalton-model/scripts/model_edit.py next-path --workspace-dir . --ticker <TICKER>`（有起点模型时补 `--baseline <起点模型>`）绑定本轮输出路径 `<新候选路径>`，随后按是否有预填计划分两支执行：
     - **有预填计划（先生成预填稿，再在其上增量落盘至 `<新候选路径>`）**：
       1) 将预填计划写入临时预填稿 `<R>/model_dump/actuals_prefill.xlsx`（仅作中间文件，保留 `model/` 版本号与发布回执给最终候选）：`python3 .agents/skills/dalton-model/scripts/model_edit.py apply --baseline <起点模型> --ticker <TICKER> --plan <R>/model_dump/actuals_plan.json --out <R>/model_dump/actuals_prefill.xlsx --workspace-dir . --fingerprint <fingerprint.json> --coord-map-out <R>/model_dump/actuals_prefill_coord_map.json --mode update --staging --skip-recalc`（有基线哈希约束时补 `--expected-baseline-sha256 <起点64位SHA-256>`）。
       2) 对 `<R>/model_dump/actuals_prefill.xlsx` 重提指纹到 `<R>/model_dump/<TICKER>-prefill-fingerprint.json`，再以预填稿为 `--baseline` 合并前序坐标映射落盘到 `<新候选路径>`：`python3 .agents/skills/dalton-model/scripts/model_edit.py apply --baseline <R>/model_dump/actuals_prefill.xlsx --ticker <TICKER> --plan <edit_plan.json> --out <新候选路径> --workspace-dir . --fingerprint <R>/model_dump/<TICKER>-prefill-fingerprint.json --prior-coord-map <R>/model_dump/actuals_prefill_coord_map.json --coord-map-out <R>/model_dump/coord_map.json --mode update`（在 `<edit_plan.json>` 中补齐待定清单行项、反算驱动假设、扩展预测期并调整预测，同时完成复算）。
       3) 同一轮内还需在 `<新候选路径>` 上继续增量补改时，以 `<新候选路径>` 同时作为 `--baseline` 与 `--out`，并加 `--in-place --prior-coord-map <R>/model_dump/coord_map.json --expected-baseline-sha256 <当前候选64位SHA-256>`。
       4) 交付前，流水线会按最终候选与累计坐标映射一次性同步 `mapping.json` 的待定格，并独立执行可选合计行核对 `model_actuals_autofill.py verify`（核对结果仅作提示，保持映射文件与建模结论不变）。详细步骤见 `references/rollforward.md` 第 2、3 步。
     - **无预填或预填失败（照常规首次落盘）**：直接从起点模型统一执行 `python3 .agents/skills/dalton-model/scripts/model_edit.py apply --baseline <起点模型> --ticker <TICKER> --plan <edit_plan.json> --out <新候选路径> --workspace-dir . --fingerprint <fingerprint.json> --coord-map-out <R>/model_dump/coord_map.json --mode <build|update>`（有基线哈希约束时补 `--expected-baseline-sha256 <起点64位SHA-256>`），执行扩列（保持原 `<calcPr>`）、只改目标单元格、在候选落盘前先从母本恢复非目标公司表与外链/插件/未改公式缓存，再在临时副本用 LibreOffice 复算并仅合并非错误计算值。
   - **大脚本与大文件分段写**：较大的建模脚本或编辑计划按工作表或分节分段完成——先写主框架，再逐段追加或拆成小模块文件，每次写入控制在 300 行以内，每完成一段即运行或检查一段；修改既有模型或大文件时通过 `model_edit.py` 或局部替换完成，保留原表缓存与冻结窗格；已产出的大段中间结果（数据表、核对输出）存为文件，后续按需只读目标片段。
3. **一致预期快照与差异对照**（详见 `.agents/skills/dalton-model/references/sanity-check.md`）：
   - 运行 `python3 .agents/skills/dalton-model/scripts/model_consensus.py write-snapshot --model <当前候选路径> --ticker <TICKER> --consensus <consensus_items.json> --coord-map <R>/model_dump/coord_map.json` 将外部参考值写入独立快照区，运行 `python3 .agents/skills/dalton-model/scripts/model_consensus.py diff --model <当前候选路径> --ticker <TICKER> --research-dir <R> --consensus <consensus_items.json>` 在 `<R>/model_dump/` 生成 `consensus-diff.md` 与 `consensus-diff.json`。
   - 超阈值项拆源复核一次：若需调整自身驱动假设，先对 `<当前候选路径>` 重提指纹并取其当前 64 位 SHA-256，再用下述第 4 步相同的增量 `model_edit.py apply` 命令（`--baseline <当前候选路径> --out <当前候选路径> --in-place --prior-coord-map <R>/model_dump/coord_map.json --coord-map-out <R>/model_dump/coord_map.json --expected-baseline-sha256 <当前候选64位SHA-256>`）只改驱动假设并合并坐标映射，随后按最新模型哈希重跑 `model_consensus.py diff` 刷新差异表；有可核实独立依据则保留并在对照表与变更记录写明一句具体理由。
4. **本轮范围检查与最多两轮修改回路**：
   - 运行 `python3 .agents/skills/dalton-model/scripts/model_check.py check --workspace . --ticker <TICKER> --research-dir <R> --candidate <当前候选路径> --baseline <起点模型> --fingerprint <fingerprint.json> --coord-map <R>/model_dump/coord_map.json --workflow company-model --mode <build|update> --fix-round <0|1|2>`，在免语言审查目录 `<R>/model_dump/` 输出 `model-check.md`、`model-review-pack.md`、`model-verification.json` 与（存在未决项时）`remaining-issues.md`：
     - **基线参数**：新建模型尚无起点原模型时，省略 `--baseline` 与 `--fingerprint`（按全量新模型检查）；有起点原模型时，首查与各轮复查的 `--baseline` 与 `--fingerprint` 始终指向本轮开始前的起点原模型及其初次指纹（定点修改时生成的 `<TICKER>-fix<N>-fingerprint.json` 仅供 `model_edit.py apply --in-place` 使用）。
     - **从多公司整本拆出单家**：在 `model_check.py check` 的首查与各轮复查命令末尾均补充 `--extract-single`（目标即 `--ticker`，复查保持与首查同一组参数），归属其他公司的被移除工作表汇总为一条说明，保留工作表照常检查；目标公司工作表与共享工作表被移除时照常按缺失工作表报告。
   - 检查只对本轮改动单元格、转实际值列、新增期间列与预测区做判定，结果分为「本轮可修 / 基线遗留 / 缺证据 / 不适用」四类，仅「本轮可修」交回建模方定点修改，最多两轮。定点修改必须以当前候选为基础应用增量（切勿把增量计划重新应用到起点原模型）：
     1) 对当前候选重提指纹：`python3 .agents/skills/dalton-model/scripts/model_fingerprint.py <当前候选路径> --ticker <TICKER> --out <R>/model_dump/<TICKER>-fix<N>-fingerprint.json`；
     2) 以当前候选同时作为 `--baseline` 与 `--out` 执行增量修改：`python3 .agents/skills/dalton-model/scripts/model_edit.py apply --baseline <当前候选路径> --ticker <TICKER> --plan <fix_plan.json> --out <当前候选路径> --in-place --workspace-dir . --fingerprint <R>/model_dump/<TICKER>-fix<N>-fingerprint.json --prior-coord-map <R>/model_dump/coord_map.json --coord-map-out <R>/model_dump/coord_map.json --expected-baseline-sha256 <当前候选64位SHA-256> --mode <build|update>`；
     3) 按最新模型哈希重跑 `python3 .agents/skills/dalton-model/scripts/model_consensus.py diff --model <当前候选路径> --ticker <TICKER> --research-dir <R> --consensus <consensus_items.json>` 刷新 `consensus-diff.md/.json`，再用与本步首查同一组完整参数执行复查（仅递增 `--fix-round`，拆出单家时继续保留 `--extract-single`）：`python3 .agents/skills/dalton-model/scripts/model_check.py check --workspace . --ticker <TICKER> --research-dir <R> --candidate <当前候选路径> --baseline <起点模型> --fingerprint <fingerprint.json> --coord-map <R>/model_dump/coord_map.json --workflow company-model --mode <build|update> --fix-round <1|2>`。
   - 凡盘上存在可读候选模型，无论零问题通过（`pass`）还是两轮后留有未决项或检查/复算超时降级（`delivered_with_open_issues`），均生成终态账本并顺畅交付。

### 工作流关闭或中断后的手动降级与续做

- **纯手动路径（未启用工作流且本线程未启动过工作流运行）**：按上述 1–4 步顺序手动执行各脚本（第 2 步首次落盘用起点模型生成 `<当前候选路径>`；第 3 步一致预期返工与第 4 步最多两轮定点修改，均对 `<当前候选路径>` 重提指纹，使用第 4 步的增量 `model_edit.py apply` 命令加 `--in-place`、`--prior-coord-map` 与 `--expected-baseline-sha256` 原地叠加并刷新差异表）。
  - 执行第 4 步检查时加上 `--manual`：`python3 .agents/skills/dalton-model/scripts/model_check.py check --workspace . --ticker <TICKER> --research-dir <R> --candidate <当前候选路径> --baseline <起点模型> --fingerprint <fingerprint.json> --coord-map <R>/model_dump/coord_map.json --workflow company-model --mode <build|update> --fix-round <0|1|2> --manual`；
  - 若检查或复算异常需直接补写终态账本，同样加上 `--manual`：`python3 .agents/skills/dalton-model/scripts/model_check.py write-ledger --workspace . --ticker <TICKER> --research-dir <R> --candidate <候选路径> --kind modeling --failed-stages <失败阶段列表，如 check,consensus> --workflow company-model --mode <build|update> --manual`（可按需补充 `--baseline <起点模型>`、`--reason "<原因>"`）；
  - 传入 `--manual` 会让账本直接写入 `run_id=null`，跳过研究目录中其他线程留下的 `.progress.json` 或旧账本编号。收尾调用 `dalton_check_done` 时省略 `run_id`，在 `params` 中传入 `"manual": true`。
- **已有工作流运行的续做路径（本线程存在工作流运行记录，`<R>/.progress.json` 记有 `run_id`）**：
  - 优先用 `RunWorkflow(..., resume="<run_id>")` 续跑至 `completed`；续跑会生成新的已完成运行，收尾传入该已完成运行的 `run_id` 调用 `dalton_check_done`（不加 `"manual": true`）。
  - 若该工作流运行已在本线程终止（`failed` / `cancelled` / `timed_out`）且无法续跑、改由主智能体手动补跑脚本与账本：执行 `model_check.py check` 或 `write-ledger` 时以该已终止运行的 `run_id` 为准（可显式传 `--run-id`，脚本亦优先读取当前 `<R>/.progress.json`），收尾调用 `dalton_check_done` 时**同时传 `run_id="<该已终止运行的 run_id>"` 与 `params` 中的 `"manual": true`**，由核对器核实该 `run_id` 属本线程已终止的同名工作流并核验全部产物。
- 若 `workflow.enabled` 开启但工具列表暂未出现 `RunWorkflow`，先用 Read 工具读取 `.agents/skills/run-workflow/SKILL.md` 后重试。
- 用户反馈冻结窗格或分节标题行底色问题时，可运行 `python3 .agents/skills/dalton-model/scripts/model_style.py fix-view <当前模型路径> --out <下一版本路径>` 生成下一版本。

### 运行开头看模型是否落后

引用本方数字的技能在启动时运行 `python3 .agents/skills/dalton-model/scripts/model_status.py --workspace-dir . --latest-disclosed <最新已披露季度>`。`<最新已披露季度>` 是公司最近一份财报的财季，如 `3Q26`；拿不准时省略这个参数。返回的 `lagging`（模型实际值是否落后于最新已披露季度）为 `true`、`false` 或 `unknown`（无法判断）。`lagging` 为 `false` 或 `unknown` 时照常运行；为 `true` 时看两件事：本次运行剩下的时间够不够做完业绩后更新，能不能写工作区。

- 时间够、能写工作区（如每周复盘、异动分析、财报前瞻）：先按上文「二、标准执行流程」以 `mode="update"` 完成业绩后更新，再按「三、收尾登记、完成核对与回复格式」第 1 条登记新版本并把 `current` 指向它，下一次运行读到的就是新版本；报告用新版本的数字。
- 时间紧、能写工作区（如每日多空跟踪、财报快讯）：照常引用现有版本，报告里写明「<最新已披露季度> 实际值待更新」，并在议程 `open_questions` 写一条以「【模型】」开头的模型待办（写明待补实际值的季度；格式见下文「定点修改」末段，议程已有同一件事的模型待办时沿用那一条）。
- 只读工作区或无写入权限时：照常引用现有版本，写明「<最新已披露季度> 实际值待更新」，跳过模型待办。
- 业绩后更新未完成时，报告照常发出：沿用现有版本的数字，写明「<最新已披露季度> 实际值待更新」；能写工作区时再写一条模型待办。

### 定点修改（只改驱动假设格）

已有登记模型、本轮新信息只改变几个驱动假设（模型里手填、其余行由公式算出的假设格，如增速、利润率）时，其他技能在本次运行里直接按下面顺序基于起点模型生成新版本（区别于上文第 4 步检查回路中的原地修复）。填新季度实际值、滚动加季度和新建模型按上文「二、标准执行流程（`company-model` 工作流）」执行。`<起点模型>` 是 `data/models.json` 当前版本的文件，`<R>` 是 `research/<YYYY-MM-DD>-fix-<TICKER>/`（与当天 `company-model` 的研究目录分开），`<脚本目录>` 是 `.agents/skills/dalton-model/scripts`。

1. 运行 `python3 <脚本目录>/model_edit.py next-path --workspace-dir . --ticker <TICKER> --baseline <起点模型>` 取得 `<新版本路径>`；运行 `python3 <脚本目录>/model_fingerprint.py <起点模型> --ticker <TICKER> --out <R>/model_dump/<TICKER>-fingerprint.json` 提取基线指纹。
2. 编辑计划 `<R>/model_dump/fix_plan.json` 的 `cell_edits`（单元格修改列表）只写驱动假设格（`{"sheet": ..., "cell": ..., "value": ...}`），并填写 `changelog_entry`（变更记录条目）。运行 `python3 <脚本目录>/model_edit.py apply --baseline <起点模型> --ticker <TICKER> --plan <R>/model_dump/fix_plan.json --out <新版本路径> --workspace-dir . --fingerprint <R>/model_dump/<TICKER>-fingerprint.json --coord-map-out <R>/model_dump/coord_map.json --mode update`。
3. `python3 <脚本目录>/model_consensus.py diff --model <新版本路径> --ticker <TICKER> --research-dir <R> --consensus <最近的 consensus_items.json>` 刷新与一致预期的差异表。
4. `python3 <脚本目录>/model_check.py check --workspace . --ticker <TICKER> --research-dir <R> --candidate <新版本路径> --baseline <起点模型> --fingerprint <R>/model_dump/<TICKER>-fingerprint.json --coord-map <R>/model_dump/coord_map.json --workflow company-model --mode update --fix-round 0 --manual` 检查一遍；检查发现的未解决问题写进新版本登记的 `reason`（变更原因）。
5. 两项结果都可用时才登记：第 2 步 `apply` 返回的 `recalc_status`（复算状态）为 `success`，第 4 步 `final_status`（最终检查状态）不是 `failed_unusable`（不可用）；任一项不满足就按下文写模型待办。第 3 步差异表的 `empty_reason`（为空原因）为 `not_run`（例如缺一致预期比对文件）时照常登记，报告里注明「本轮缺少可比数据」。登记沿用「三、收尾登记、完成核对与回复格式」第 1 条的 `knowledge_read` / `knowledge_update(doc="models")` 写法，但跳过其中运行 `model_actuals_autofill.py status` 的一步：`path` 写工作区相对路径（`model/<TICKER>-model-vNN.xlsx`，由 `<新版本路径>` 去掉工作区目录前缀得到），`actuals_through` 照抄上一版（上一版没有这个字段时省略），`key_outputs` 更新改动的驱动和受影响的结果。

报告里写一句：「本轮更新模型 v02 → v03：驱动 A 由 a1 到 a2；FY2027 EPS 由 x1 到 x2；与一致预期差异由 d1 到 d2，理由……」。任何一步没做成时，报告沿用原版本的数字，并在议程写一条模型待办（`open_questions`，问题以「【模型】」开头，写明要改的驱动、依据和期间；`knowledge_update` 必须带 `reason`，议程写法见 `.agents/skills/dalton-agenda/SKILL.md`）。

### 共用假设（跨模型引用）

- **拥有方（公司模型）**：登记版本时，把其他模型会用到的本公司数字在 `key_outputs`（关键输出）中加上 `shared_id`（共用输出编号，1–64 位小写字母、数字或下划线）。判断标准：该数描述本公司自身的经营或估值，且其他模型的收入、成本或投资收益依赖它（例如公司 `AAA` 的某项收入或股权总值）。`shared_id` 一经使用保持稳定；区分不同期间时，可在 `shared_id` 末尾附期间（如 `cloud_capex_fy2027`），或共用同一 `shared_id` 并通过 `period`（期间）字段区分，同一份模型内保持一致；存在情景开关时在 `basis`（口径）写明取值对应的情景。
- **引用方（公司模型）**：模型用到另一公司模型拥有的数字（例如 `BBB` 引用 `AAA`）时，在工作簿单设输入单元格并在最右备注列写来源，登记版本时写入 `shared_inputs`（共用假设输入）。其中 `ref`（引用定位）填拥有方的 `workspace_id`（工作区 ID）、`doc_key`（文档键，固定填 `"models"`）、`version_no`（拥有方 `models` 知识文档的整数版本号，区别于文件名里的 `vNN`）、`entry_id`（拥有方的 `shared_id`）和 `relation`（引用关系，`assumes`〔直接沿用〕或 `derived_from`〔换算后采用〕）；同级填写 `cell`（本模型单元格）、`owner_label`（拥有方与模型版本，如 `AAA v02`）、`owner_value`（拥有方取值）、`own_value`（本模型取值）、`unit`（单位）、`period`（期间）、`adopted`（是否采纳）和 `note`（换算口径或理由）。
- **工作簿「共用假设」小表**：在 `README & Changelog` 工作表中单列「共用假设」小表，由分析师按登记内容填写，各列与 `shared_inputs` 字段对应：

| 名称 | 本模型单元格 | 拥有方与版本 | 拥有方取值 | 本模型取值 | 单位与期间 | 采用方式 | 换算口径或理由 | 对账字段（对账模型填） |
|---|---|---|---|---|---|---|---|---|
| `name` | `cell` | `owner_label`、`ref.version_no` | `owner_value` | `own_value` | `unit`、`period` | `relation`、`adopted` | `note` | `pair_id`、`side`、`tolerance` |

- **收到待复核时**：拥有方改版且数值变化后，本工作区议程自动收到「【模型】共用假设待复核」（`origin`〔来源〕为 `"model"`）。采纳新值时按上文「定点修改」修改输入单元格并将 `ref` 与取值更新到新版本；保留原值时将 `adopted` 设为 `false` 并在 `note` 写明理由。采纳或保留原值后，均按 `.agents/skills/dalton-agenda/SKILL.md` 关闭该条议程待办（用两条 `set` 操作将 `/open_questions/<id>/status` 设为 `"resolved"` 并填写 `resolution`〔处理结论〕），否则 `model_shared.py` 会继续将其标为待复核。
- **只读核对脚本**：运行 `python3 .agents/skills/dalton-model/scripts/model_shared.py --workspace .`（需可贴进报告的文字时补 `--md`）。如需对照拥有方最新登记版本，按拥有方逐个调用 `knowledge_read(doc="models", workspace_id="<拥有方工作区ID>")`，将各返回对象收进一个 JSON 数组存为 `data/shared/owners.json` 后传入 `--owners data/shared/owners.json`，比较结果看默认 JSON 输出的 `owners_latest`（拥有方最新版本对照结果）。
- **报告写法**（以虚构代码 `AAA`、`BBB` 占位）：

| 情形 | 报告写法 |
|---|---|
| 直接沿用（`assumes`，`adopted=true`） | 「<指标>：沿用 `AAA` 模型 v02（X）」 |
| 换算后采用（`derived_from`，`adopted=true`） | 「<指标>：由 `AAA` 模型 v02（X）按 <换算口径> 换算为 Y」 |
| 另取独立值（`adopted=false`） | 「<指标>：本模型取 Y（`AAA` 模型 v02 为 X，理由：……）」 |
| 拥有方已改版、待复核 | 「<指标>：本模型仍沿用 `AAA` 模型 v02（X），`AAA` 已更新至 v03（待复核）」 |
| 对账对不上 | 「<关系名>：`AAA` 模型 v02 记 X，`BBB` 模型 v04 记 Y，差 Z；说明：<换算或口径说明，无则省略>；原因：……」 |

### 对账模型

一份模型主要用于把多份模型里同一条经济关系的数字放在一起核对（如 `AAA` 卖方收入对 `BBB` 买方成本、出租容量对租入容量、持股方持股市值对被投方股权总值）时：

1. **只引用、按归属保留所有权**：两侧数字各自归原公司模型拥有，本模型全部通过 `shared_inputs` 引用；仅本模型独有的汇总指标（如去重后合计）在 `key_outputs` 加 `shared_id`。
2. **按 `pair_id` 成对**：同一条关系的各项填写相同的 `pair_id`（对账对编号，1–64 位小写字母、数字或下划线）；一侧为多项之和时用 `side`（对账侧别，`"a"` 或 `"b"`）标出归属哪一侧（仅两项时可省略，按顺序分为 `a`、`b` 两侧）；`tolerance`（容许差额，与 `own_value` 同单位）可按对设定，同一对中有多项填写 `tolerance` 时取最大值，省略时默认按较大一侧的 `0.5%` 计。
3. **先换算再登记**：两侧期间或单位不同时先换算到同一口径，`own_value`、`unit`、`period` 均填换算后的值与口径，`note` 写一句可复算的换算式，`cell` 填本模型单元格供脚本核对缓存值。
4. **运行脚本并逐对处理**：运行 `python3 .agents/skills/dalton-model/scripts/model_shared.py --workspace . --md`（只读本工作区文件，`--md` 逐对输出 `[对上]`、`[对不上]`、`[待复核]`、`[信息不全]` 与可贴进报告的文字，默认 JSON 输出对应 `tied`、`off`、`stale`、`incomplete`）。对 `[对不上]`（`off`）的对账对逐个处理：属口径差异的，把差异写进 `note` 并按需设 `tolerance`；属某一方模型需更新的，只在**本工作区**议程按 `.agents/skills/dalton-agenda/SKILL.md` 留一条以「【模型】」开头的模型待办，写明是哪一方、哪个工作区、哪个版本需要更新，并在报告中按上表对账句式写明；对账模型照常交付。
5. **拥有方尚未登记时**：某一方尚无模型或尚未登记 `shared_id` 时，按来源在工作簿直接填数，先记入工作簿「共用假设」小表并注明「拥有方尚未登记」；待拥有方登记 `shared_id` 后，再补入知识层 `shared_inputs`。

## 三、收尾登记、完成核对与回复格式

1. **知识层模型登记**：
   - 登记前可运行 `python3 .agents/skills/dalton-model/scripts/model_actuals_autofill.py status --workspace-dir . --ticker <TICKER> --model <最终模型路径>` 读取 `actuals_through`（含 `period` 与 `period_end`）；若返回非空，补充 `"source": "autofill"`（最终候选实际合入了预填写入时）或 `"source": "manual"`（手工填数时）写入版本记录的 `actuals_through` 字段；**若 `status` 报错、无输出或 `actuals_through` 为空，直接省略 `actuals_through` 字段，照常调用 `knowledge_update(doc="models")` 并交付**。
   - 先调用 `knowledge_read(doc="models")` 取 `latest_version_no` 作为 `base_version`（尚无记录时传 `null`），再调用 `knowledge_update(doc="models", ...)` 登记本次最终模型路径、`id`（如 `v03`）、`created_at`、`reason`、`recalculated`、`actuals_through`（可选，取自上一步 `status`）与关键输出单元格 `key_outputs`，并将 `current` 指向新版本。若本轮研究目录存在 `model_dump/forecast-vs-actual.json`（业绩后更新时流水线生成的模型预测对账），其 `prior_path`、`new_model` 分别对应起点模型和本次登记的模型路径，且 `prior_sha256`、`new_model_sha256` 分别等于同目录 `model_dump/model-verification.json` 中的 `baseline_sha256`、`final_model_sha256`，则把文件中的 `prior_forecast_check`（上一版预测对账记录）原样写入新版本记录；未全部匹配时省略该字段。
   - `knowledge_update(doc="models", base_version=..., ops=[...])` 的常规追加形状：`[{"op": "append", "path": "/versions", "value": {"id": "v03", "path": "model/PDD-model-v03.xlsx", "created_at": "...", "reason": "...", "recalculated": true, "actuals_through": {"period": "FY2026Q3", "period_end": "2026-09-30", "source": "autofill"}}}, {"op": "set", "path": "/current", "value": "v03"}]`；首次建档时用 `base_version=null` 与 `op="create"` 写入 `{"schema_version": 1, "versions": [...], "current": "v01"}`（完整语法见 `.agents/skills/dalton-knowledge/SKILL.md`）。
   - **关键输出 `key_outputs` 推荐登记内容**（其他技能通过 `python3 .agents/skills/dalton-model/scripts/model_status.py --workspace-dir .` 读取这些条目作为本方数字；按公司实际取舍）：
     - 结果类（`"kind": "output"`，可省略）：本财年、下一财年、下一季度的收入、经营利润（或经营利润率）、稀释 EPS，各在 `basis` 写明口径（GAAP〔美国公认会计准则〕 / Non-GAAP〔非公认会计准则〕）；目标价或每股价值。
     - 驱动类（`"kind": "driver"`）：对下一财年 EPS 影响最大的 3–5 个驱动假设（如云收入增速、资本开支、经营利润率），与 `drivers.json` 中带 `sensitivity.model_ref` 的驱动对应。
     - 跨公司共用项：拥有方 `shared_id`（共用输出编号）、引用方 `shared_inputs` 与对账对登记规则见上文「共用假设（跨模型引用）」与「对账模型」小节。
     - 每条必填 `name` 与 `cell`（如 `Model!F40`），并写 `period`（如 `FY2027`、`4Q26`）、`value` 和 `unit`。`unit` 从以下取值中选一个：金额 `USD`、`USD_mn`、`USD_bn`、`HKD`、`HKD_mn`、`HKD_bn`、`CNY`、`CNY_mn`、`CNY_bn`、`CNY_100mn`，每股数 `per_share`，比率 `pct`、`bp`，倍数 `x`，数量 `count`、`count_mn`，其他 `other`；数值暂缺时省略 `value`。
     - 结果类示例：`{"name": "Diluted EPS", "cell": "Model!F40", "value": 7.1, "unit": "per_share", "period": "FY2027", "kind": "output", "basis": "Non-GAAP"}`；驱动类示例：`{"name": "资本开支", "cell": "Model!F25", "value": 75.0, "unit": "USD_bn", "period": "FY2027", "kind": "driver", "shared_id": "cloud_capex_fy2027"}`。
2. **完成契约核对（汇报完成前必做）**：
   - **工作流已完成路径（含 `resume` 续跑完成）**：调用 `dalton_check_done(workflow="company-model", run_id=<已完成运行的 run_id>, params={"ticker": "<TICKER>", "workspace_dir": ".", "as_of": "<YYYY-MM-DD>", "model_path": "<如有起点模型则传入>"})`。
   - **已终止工作流的手动续做路径**：在上述 `params` 中补充 `"manual": true`，同时保留 `run_id=<本线程已终止运行的 run_id>`。
   - **纯手动路径（工作流关闭且本线程未启动过工作流运行）**：不传 `run_id`，在 `params` 中加 `"manual": true`。
   - `<R>/model_dump/` 下的机器报告免语言审查，核对器直接按终态账本核验模型可读性、哈希与阶段证据。
3. **回复用户的固定顺序**：
   - **当终态为「带问题交付」（`delivered_with_open_issues`）时，在回复最顶部原样列出 `<R>/model_dump/remaining-issues.md` 的全部条目**（未消的本轮可修项，或降级阶段名称与候选模型哈希前 12 位）。
   - **模型文件链接 + 约 10 行关键数字变更摘要**（基于最新模型与 `consensus-diff.json`）：新版本路径与基线哈希前 8 位、核心指标新旧版本与一致预期对比简表、本轮调整的关键驱动假设及每项明显差异的一句理由。本轮使用自动填充时，在此处加 2–3 行：写明自动填充的期间、写入格数（其中多少格由累计数差分得出）、填充报告 `<R>/model_dump/actuals-fill-report.md` 路径，并原样列出待定清单（待确认映射、失效映射、口径变化、与模型现有值不同或币种不同的行）供分析师查阅，直接列出并继续交付（分析师后续可直接回复说明或修改 `data/actuals/<TICKER>/mapping.json`，固定手工填的行可将 `status` 设为 `skip`）；未使用自动填充时简写一句原因。
   - **折叠附于回复末尾的检查报告摘要**：四类问题统计表、复算引擎说明（注明单引擎复算）与扩展条件格式变动提示（如有）。

## 四、常见错误与正确做法

| 错误 | 看起来是什么样 | 正确做法 |
|---|---|---|
| 把公式改成了数字 | 原来 `=GMV×take rate` 的收入行变成固定数字 | 保留公式，只改 GMV 增速和 take rate 假设 |
| 由季度汇总的年度列留着假设 | 2027E 收入是四季之和，增速却手填 15% | 年度增速写成 `=2027E收入/2026E收入-1`，套衍生比率格式 |
| 把一致预期直接写进结果格 | 预测利润行直接填入市场均值或引用外部快照格 | 独立驱动算出本方预测，外部快照放独立对照区并保持公式隔离 |
| 套用了别的格式 | 表头深蓝、字号 10，与原模型不一致 | 照原模型或内置默认模板（Arial 8、亮蓝表头 `3366FF`、假设格浅米黄 `FFFFC8`） |
| 单次写整份大脚本或整本重写 | 一次回复输出整份大文件导致截断重来，或从头重写整本 `.xlsx` 导致冻结窗格错位、非目标公司缓存清空 | 按工作表或分节分段编写（每次 300 行以内、分段运行检查）；修改通过 `model_edit.py` 或局部替换并恢复母本缓存 |
| 集团和分部脱节 | 集团营业利润与分部之和差额巨大且无调节项 | 集团营业利润 = 分部之和 + 总部及抵销（单列），差额有据可查 |
| 现金和股本不联动 | 净现金很多却无利息增长，回购后股数保持原值 | 利息随现金滚存，回购与股权激励同步反映在股数滚存中 |

## 参考文件

- `.agents/skills/dalton-model/references/forecast-rules.md`：版面样板、公式写法、各部分预测方法与净现金公司示例。
- `.agents/skills/dalton-model/references/format-spec.md`：基金格式手册、内置默认模板与 `apply_cell_style` 角色说明。
- `.agents/skills/dalton-model/references/rollforward.md`：在原模型上滚动维护与受控原地编辑的详细步骤。
- `.agents/skills/dalton-model/references/sanity-check.md`：一致预期取数、独立快照区、差异表、返工复核与跨模型对账说明。
