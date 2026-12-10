---
name: dalton-weekly-review
description: "在 Home 对全覆盖名单做周度异动筛选及盈利修正与估值归因，对核心覆盖逐家五源深挖、观察名单按命中定向检索，汇总一周观点变化与投资建议。用于每周复盘全组合覆盖标的的边际变化与投资机会；属于跨公司多支线深度工作流，耗时较长。"
command: weekly-review
depends_on_skills: [dalton-conventions, run-workflow, dalton-model]
---

# Dalton 覆盖周报与周会启动器（`dalton-weekly-review`）

Fund methodology: .agents/skills/dalton-conventions/SKILL.md — read before the first deliverable.
公司认知按 `.agents/skills/dalton-knowledge/SKILL.md` 的读序读（`agent.md` 托管块 → `thesis.md` → `debate.md` → 按需 `drivers.md`、`management.md`、`verdicts.md`、`agenda.md`）；收尾按 `.agents/skills/dalton-agenda/SKILL.md` 的三步。

## 运行位置与职责边界

1. **先读 `run-workflow`**：执行本 skill 第一步必须先用 Read 工具读取 `.agents/skills/run-workflow/SKILL.md` 了解 workflow 规范（workflow 启用时，加载本 skill 会自动解锁 `RunWorkflow`）。
2. **在 Home 运行**：周会是跨公司的全局复盘，在 `Home` 工作区由研究总监（Chief of Staff）运行（对应每周末自动任务 `dalton-director-weekly.json`）。
3. **只读兄弟工作区、只写周会目录**：
   - 子智能体通过相对路径读取各公司工作区的知识层（如 `../<TICKER>/thesis.md`、`../<TICKER>/debate.md`、`../<TICKER>/verdicts.md`、`../<TICKER>/data/consensus/`；批量概览可先调 `dalton_coverage_board`）；
   - 所有过程产物只写入 `Home/dalton/research/weekly-<end>/`，最终周会稿写入 `Home/dalton/drafts/<end>-weekly.md`；
   - **严禁直接跨工作区修改各公司的知识层文件**：对各公司知识层（如 `drivers` 的周度股价驱动记录、`debate`、`thesis`）的修改建议，一律写成提案文件 `Home/dalton/research/weekly-<end>/proposals/<TICKER>.json`。

---

## 执行流程

### 第 1 步之前：检查未完成的 run（中断续跑）

- 读 `dalton/research/weekly-<end>/.progress.json`（及 `dalton/research/` 下其他 `*/.progress.json`），看是否有本 workflow 的 `status` 不是终态（`completed`/`failed`/`cancelled`）的 run。
- 有未完成的 run 时不要新开 run：用**原参数**调用 `RunWorkflow(workflow="weekly-coverage-review", params={...原参数..., "progress_path": "dalton/research/weekly-<end>/.progress.json"}, resume="<.progress.json 里的 run_id>")` 续跑；label、prompt 哈希与产物哈希都一致的已完派发会直接复用，不重复派子任务。若前一次 run 因 `block` 等原因提前停止，修复问题后同样用**原参数**加 `resume` 重跑（workflow 返回值里已提供 `resume_hint`）。
- 全新启动时也在 `params` 里带上 `"progress_path": "dalton/research/weekly-<end>/.progress.json"`，让中断后的 run 可被发现与续跑。

### 第 1 步：确定窗口终点与路径

1. **窗口定义**：
   - `end`：最近一个完整交易日收盘日期（`YYYY-MM-DD`）；
   - `base`：上周同一工作日收盘日期（默认 `end` 往前 7–8 个自然日，对齐 1W 完整交易周）；
<!-- DALTON_CAP:batch4_connectors -->   - 港股、A 股或美股休市日在周会稿开头注明，休市市场不参与当周横截面比较；港股与 A 股覆盖标的全量接入深度检索（<!-- DALTON_CAP:cn_hk -->除内部研究库、AlphaEngine、新闻与 X 外，统一通过 `dalton_cnhk`（`filings` / `ask`）检索巨潮/港股公告、资金流、两融、龙虎榜、回购分红与 AH 溢价，港股披露易未覆盖时用 `WebSearch` 查 HKEXnews 原文链接；平台财务表仅作二手初值，核心财务数回公告核实<!-- DALTON_CAP_ELSE -->除公开新闻、卖方点评与 X 外，统一通过 `WebSearch` 与 `web_fetch` 检索港交所披露易 `site:hkexnews.hk`、巨潮资讯网及公司 IR 法定公告原文，核实业绩、回购分红与核心财务数字<!-- /DALTON_CAP -->，回报核对复权、分红、拆股与币种）。
<!-- DALTON_CAP_ELSE -->   - 港股、A 股或美股休市日在周会稿开头注明，休市市场不参与当周横截面比较；港股与 A 股覆盖标的全量接入深度检索（<!-- DALTON_CAP:researchdata_bridge -->除内部研究库、AlphaEngine、新闻与 X 外，统一通过 `researchdata.finance(route="cn-hk", operation="filings"|"ask", ...)` 检索巨潮/港股公告、资金流、两融、龙虎榜、回购分红与 AH 溢价，港股披露易未覆盖时用 `WebSearch` 查 HKEXnews 原文链接；平台财务表仅作二手初值，核心财务数回公告核实<!-- DALTON_CAP_ELSE -->除公开新闻、卖方点评与 X 外，统一通过 `WebSearch` 与 `web_fetch` 检索港交所披露易 `site:hkexnews.hk`、巨潮资讯网及公司 IR 法定公告原文，核实业绩、回购分红与核心财务数字<!-- /DALTON_CAP -->，回报核对复权、分红、拆股与币种）。
<!-- /DALTON_CAP -->2. **覆盖名单路径**：`Home/dalton/coverage.yaml`（工作区内相对路径 `dalton/coverage.yaml`）。
3. **看板快照**：调用一次 `dalton_coverage_board()`，把返回的 JSON 原样写入 `dalton/research/weekly-<end>/board.json`，供周会稿取各公司的本方模型状态；调用失败就跳过这一步，照常继续。

### 第 2 步：启动 `weekly-coverage-review` Workflow

调用 `RunWorkflow` 运行预置的 `weekly-coverage-review` 工作流：

```json
{
  "workflow": "weekly-coverage-review",
  "params": {
    "home_dir": "dalton",
    "end": "YYYY-MM-DD",
    "coverage_path": "dalton/coverage.yaml",
    "progress_path": "dalton/research/weekly-<end>/.progress.json"
  }
}
```

Workflow 不可用时：
- **`workflow.enabled` 已关闭**（工具列表本来就不会有 `RunWorkflow`）：主智能体按下列四阶段的顺序手动执行，并逐阶段核对产物。
- **否则**（`workflow.enabled` 未关闭）：`RunWorkflow` 不在工具列表时，先用 **Read 工具**（不要用 Bash `cat`）读 `.agents/skills/run-workflow/SKILL.md` 后重试；仍没有就停下，告诉 PM「RunWorkflow 不可用」，不要自行手动派发 Task 子智能体代跑。

#### Workflow 内部四阶段概览（仅当 `workflow.enabled` 关闭时按此顺序手动执行）：
1. **阶段 1：筛选与归因（`筛选`）**：
   - 运行 `.agents/skills/dalton-weekly-review/scripts/screen_movers.py` 与 `.agents/skills/dalton-weekly-review/scripts/attribution.py`；
   - 输出 `dalton/research/weekly-<end>/screen.json` 与 `attribution.json`；
   - **数据完备性门禁**：若 `screen.json` 返回 `ok: false`（超过一半美股缺少最新一根日线），立即中止周会并说明“最新交易日行情尚未就绪，不下结论”。
2. **阶段 2：Core 逐家并行五源深挖（`Core 逐家`）**：
   - 持仓 Core 排最前；每家派一个 `dalton-evidence` 子智能体（遵守“一次只查一家公司”纪律，预算受平台单次运行 64 个子智能体上限约束）；
   - 按 `.agents/skills/dalton-weekly-review/references/core-five-sources.md` 检索五类来源，结合 `screen.json` 与 `attribution.json` 写出 `dalton/research/weekly-<end>/core-<TICKER>.md`；
   - 若有知识层更新建议（含本周 EPS vs 倍数归因写入 `drivers`），输出 `dalton/research/weekly-<end>/proposals/<TICKER>.json`。
3. **阶段 3：Watch 命中定向检索（`Watch 命中`）**：
   - 只对阶段 1 命中的 Watch 公司派 `dalton-evidence` 子智能体（超出 64 槽位上限的余下命中公司写进“口径与缺口”，下次优先）；
   - 按 `.agents/skills/dalton-weekly-review/references/watch-rules.md` 检索并写 `dalton/research/weekly-<end>/watch-<TICKER>.md`。
4. **阶段 4：汇总与 Conviction Call（`汇总与 call`）**：
<!-- DALTON_CAP:batch4_connectors -->   - <!-- DALTON_CAP:data_jobs -->**周报开头先写“市场状态”小段**：调用 `dalton_market_regime.snapshot()` 以及 `dalton_market_regime.crowding(top=5, order="high")`、`dalton_market_regime.crowding(top=5, order="low")`，在周会稿开头增加“市场状态”一小段，概述美股顶部/底部阶段与提醒、动量、A 股/港股/亚洲读数以及指数拥挤度最高/最低的前 5 个板块（标明数据日期；若 `stale=true` 则在周会稿文末“口径与缺口”节〔承担报告 `## 附注` 的作用〕或推送稿 `## 来源` 节注明数据滞后，正文不写 `stale=true` 或 `as_of` 字段名）；<!-- /DALTON_CAP -->
<!-- DALTON_CAP_ELSE -->   - **周报开头先写“市场状态”小段**：调用 `macro(route="market-regime", operation="snapshot")` 以及 `macro(route="market-regime", operation="crowding", top=5, order="high")`、`macro(route="market-regime", operation="crowding", top=5, order="low")`，在周会稿开头增加“市场状态”一小段，概述美股顶部/底部阶段与提醒、动量、A 股/港股/亚洲读数以及指数拥挤度最高/最低的前 5 个板块（标明数据日期；若 `stale=true` 则在周会稿文末“口径与缺口”节〔承担报告 `## 附注` 的作用〕或推送稿 `## 来源` 节注明数据滞后，正文不写 `stale=true` 或 `as_of` 字段名）；
<!-- /DALTON_CAP -->   - 对 Core 中标记 `call_candidate: true` 的公司（最多 3 家）按 `.agents/skills/dalton-call/SKILL.md` 做六条证据门禁与 `thesis.underwriting` 赔率核对，输出 `call-<TICKER>.md`（不过门槛即输出《门禁未通过声明》：缺口 + 已完成的赔率卡与三层保护）；
   - 每家 Core 公司写一行本方模型状态：`dalton/research/weekly-<end>/board.json` 存在时取其中的 `companies[].model`，写当前版本、实际值期间、是否落后（`lagging=true` 写「落后」，`false` 写「未落后」，`null` 写「待判断」）；没有模型（`has_model=false`）时写「尚未建立」；`model` 为 `null` 或没有快照时写「本周未读到」；
   - 按 `.agents/skills/dalton-weekly-review/templates/weekly.md` 汇总全部材料、各公司本周 `verdicts.md` 与 `proposals/`，生成周会稿 `dalton/drafts/<end>-weekly.md`；**若本月触发了月度复盘（判断标准见下方"每月第一期周报附月度复盘"），本阶段负责把复盘一节追加到周会稿末尾，并单独写入归档文件 `dalton/drafts/<YYYY-MM>-monthly-review.md`**。

### 第 3 步：提案交办（`delegate_to_analyst`）与议程批注（`dalton_agenda_note`）

Workflow 完成后，研究总监在 Home 执行收尾动作：
1. **交办知识层修改提案**：
   - 遍历 `dalton/research/weekly-<end>/proposals/*.json`；
   - 对每家有提案的公司，调用 `delegate_to_analyst(question=..., workspace_id=..., report_back=True)` 派单给该公司工作区分析师（无人值守运行已开启 `auto_approve_handoffs`，不会卡在确认卡上），指令分析师审阅提案并调用 `knowledge_update` / `knowledge_append_verdict` 落库。
2. **追加重点议程备注**：
   - 对本周出现重大异动、证据缺口或需要下周重点跟踪的问题，调用研究总监工具 `dalton_agenda_note` 追加到对应公司的 `agenda` 中。
3. **汇报完成前必须过完成契约（`dalton_check_done`）**：
   - **推送稿两轮语言审查与原样回复**：按 `.agents/skills/dalton-conventions/SKILL.md` §8 在调 `dalton_check_done` 前将推送正文写入 Home 工作区下的 `research/push/<end>-director-weekly.md` 并完成两轮 `check_language`，最后回复与该推送稿逐字相同。个人推送卡片按该节要求写作：`## 结论` 一两句话说清「本周组合最值得关注的变化、对我们看法的影响」（不新增原文没有的操作建议；已有行动分类时按原规则转述），术语、结论词与数字精简按对照表执行，其余放 `## 要点`；
   - 在 Home 调用 `dalton_check_done(workflow="weekly-coverage-review", run_id=<`dalton/research/weekly-<end>/.progress.json` 里的 run_id>, params={"home_dir": "dalton", "end": "<YYYY-MM-DD>", "coverage_path": "dalton/coverage.yaml"})`（研究总监角色可核对 `weekly-coverage-review` 与 `dalton-earnings-calendar`；`workflow.enabled` 已关闭、手动执行时不传 `run_id`，在 `params` 中加 `"manual": true`）；
   - `done=false` 时按 `missing` 先补齐再查（`screen.json`、`attribution.json`、`core-*.md`、周会稿、当月第一期周报〔本期 `end` 所在自然月内尚无更早日期的已完成周会稿 `dalton/drafts/<YYYY-MM-DD>-weekly.md`〕时的上月月度复盘归档 `dalton/drafts/<YYYY-MM>-monthly-review.md`〔必须存在且非空〕，以及推送稿两轮语言审查均须通过）；补不了的只能汇报“未完成”并列出缺项，不得汇报“完成”。
4. **统计与推送 PM**（完成契约通过后）：
   - 统计全覆盖公司本周事件五词分布（周会稿写中文：无变化 / 强化 / 削弱 / 证伪 / 新论点；个人推送卡片统一按 `.agents/skills/dalton-conventions/SKILL.md` §8 对照表写：维持原看法 / 原看法增强 / 原看法削弱 / 原看法失效 / 形成新看法；均不写 `NO_CHANGE` 等英文枚举）；
   - 将周会稿中的**“本周判断（3–6 条）”**与**“高确信推荐”**推送给 PM；若本周没有高确信推荐，写明在等什么，并附当前价格下的盈亏比（预期回报与所需胜率）及下行保护（生存、价值、路径风险）摘要，保留支撑原判断的关键项。个人推送卡片正文只写「高确信推荐」，不夹带英文；
   - 周会稿保留在 `Home/dalton/drafts/<end>-weekly.md` 供 PM 周会阅读（Home 不调 `publish_report`；若某条 conviction call 需作为正式报告发布，由对应公司分析师在公司工作区走 `dalton-call` 的 `publish_report(kind="conviction_call")`）。

---

## 每月第一期周报附月度复盘

月度复盘挂在**每月第一期周报**上：设本期周报截止日 `end` 所在自然月的**上一个月**为 `<YYYY-MM>`（例如 `end` 为 `2026-11-06`，则 `<YYYY-MM>` 为 `2026-10`）。阶段 4（汇总与 call）先检查归档文件 `dalton/drafts/<YYYY-MM>-monthly-review.md`（在 Home 工作区外路径为 `../Home/dalton/drafts/<YYYY-MM>-monthly-review.md`）是否已存在：若不存在，则复盘 `<YYYY-MM>` 月，将复盘写入该归档文件，并作为 `## 月度复盘（<YYYY-MM>）` 一节追加在周会稿末尾（结合各公司 `thesis.underwriting`、`thesis.house_view` 与 `verdicts.md` 复盘，若产生对某公司 `thesis` 或 `lessons` 的修改建议则一并写入 `proposals/<TICKER>.json` 交办给对应工作区分析师）：

- **复盘范围**：上月所有的方向与行动分类变化，**加上长期处于观察（等待买点 / 等待证据）或中性、从未行动的候选**——长期不行动本身就是复盘对象（正文写中文，不写 `stance`、`watch`、`neutral` 等字段名或枚举值）。
- **逐只对照投委会四问**（什么在改变客户行为和公司的经济性？为什么这个解释比竞争解释更可信？市场在哪个环节判断错了？看到什么我会认错〔双向：看到什么减仓或回补、看到什么加仓或加空〕？），逐只标出**错在哪一问**；四问都站得住的写“无错项”。
- **被轧与短期波动**：空头被轧（遭逼空被迫回补）与短期波动**不证伪基本面、不算判断错误**，但要单独记录一条“组合层面的风险是否因此变化”——被轧可以成为降低风险的理由，与论点对错分开写。
- **统计三项**：
  1. **情景覆盖率**：上月实际价格落在三档情景（bear / base / bull 价格带）之外的比例；
  2. **漏提醒次数**：改判条件已经满足、却没有发出提醒的次数。
  3. **模型关键驱动预测兑现度**：运行 `python3 .agents/skills/dalton-model/scripts/model_forecast_check.py summary --workspace-dir ../<TICKER1> --workspace-dir ../<TICKER2> … --quarters 4 --md`（列出所有 Core 公司工作区），把输出的表贴进复盘。表中按公司统计最近 1–4 个已对账季度内，本方模型比一致预期更接近实际的比例以及方向判断正确的比例；尚未对账的公司在表中显示为「暂无对账」。
- **不考核**赚没赚钱，也不考核高 conviction（高确信）判断的占比。
- **完成前检查（`dalton_check_done`）**：本期是当月第一期周报（本期 `end` 所在月份内在本期之前尚无已完成的周报 `dalton/drafts/<YYYY-MM-DD>-weekly.md`）时，完成契约会核对上月归档文件 `dalton/drafts/<YYYY-MM>-monthly-review.md` 必须存在且非空（只认上月 `<YYYY-MM>` 的归档文件）；未写或为空时会被拒绝收尾。
