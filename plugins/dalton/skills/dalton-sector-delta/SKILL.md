---
name: dalton-sector-delta
description: "行业覆盖单元的每周资料增量扫描：以行业名与成员公司名检索内部研究库，对照行业知识层判断是否构成实质性变化；无实质变化时记 `NO_CHANGE` 直接收尾。由行业自动任务每周唤醒，或手动检查行业边际变化时使用。"
depends_on_skills: [dalton-conventions, dalton-knowledge, dalton-agenda]
---

# Dalton 行业资料增量跟踪（`dalton-sector-delta`）

Fund methodology: .agents/skills/dalton-conventions/SKILL.md — read before the first deliverable.
行业认知按 `.agents/skills/dalton-knowledge/SKILL.md` 的读序读（`agent.md` 托管块 → `thesis.md` → `debate.md` → 按需 `drivers.md`、`verdicts.md`、`agenda.md`）；收尾按 `.agents/skills/dalton-agenda/SKILL.md` 的三步。

## 目标与边界

对行业覆盖单元（sector 单元）每周收一次"资料增量包"：以 `data/sector.json` 的行业名（`name` / `name_zh`）与成员公司名（`members[].name`）为检索词，<!-- DALTON_CAP:sales_notes|tmtb|funda_ai|guidepoint -->检索已启用的内部研究来源（<!-- DALTON_CAP:sales_notes -->`dalton_sales_notes`<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes,tmtb|sales_notes,funda_ai|sales_notes,guidepoint --> / <!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->`dalton_tmtb`<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb,funda_ai|tmtb,guidepoint --> / <!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->`dalton_funda_ai`<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai,guidepoint --> / <!-- /DALTON_CAP --><!-- DALTON_CAP:guidepoint -->`dalton_guidepoint`<!-- /DALTON_CAP -->）<!-- DALTON_CAP_ELSE -->通过公开新闻、行业统计与 `WebSearch` / `x_search` 扫描行业边际信息<!-- /DALTON_CAP -->，判断相对现有行业知识层是否存在**重要变化（material change）**。<!-- DALTON_CAP:wechat_mp -->可按需补充检索公众号文章库（`dalton_wechat_mp`），引用与来源口径见 `.agents/skills/dalton-conventions/references/evidence-and-sources.md`。<!-- /DALTON_CAP -->

**行业不采集单公司证券数据**（见行业议程任务说明）：SEC filing、港 A 公告、财报窗口、一致预期与股价都不采集——成员公司的这类事件由**公司侧**的 `dalton-<t>-watch` / `dalton-<t>-delta` 发现一次，再经跨单元联动向本行业产生待复核/更新候选；本技能绝不为成员公司重复采集证券类材料。<!-- DALTON_CAP:alphaengine -->`alphaengine` 的“覆盖边界”窗口模型按单一公司查询词维护游标，行业多检索词无法复用该状态，暂不扫描（`packet` 的 `skipped` 有说明）。<!-- /DALTON_CAP -->

- **零成本预检与 `<dalton_wake>`**：每周 cron（`dalton-sector-<slug>-delta.json`，北京时间 11:00）唤醒后线程首条上下文包含 `<dalton_wake>`（`probe` 为 `"schedule"`，`kind` 为 `"sector_delta"`），无信号的轮次在预检就被记 `skip`、花费为 0。
- **无重要变化不打扰 PM**：所有来源取数成功且判定不属于重要变化时，只记一条 `NO_CHANGE` 结论<!-- DALTON_CAP:sales_notes|tmtb|funda_ai|guidepoint -->并 `commit --material no`<!-- /DALTON_CAP -->，**绝不向 PM 推送消息**。出现行业级冲击时，按 `.agents/skills/dalton-conventions/references/writing.md` §1 将一、二、三阶影响分行写进增量笔记。

## 三步执行流程

### 第 1 步：读取 `<dalton_wake>` 并<!-- DALTON_CAP:sales_notes|tmtb|funda_ai|guidepoint -->运行 `collect_sector.py`

```bash
python3 .agents/skills/dalton-sector-delta/scripts/collect_sector.py collect \
  --workspace-dir .
```

脚本读取 `data/sector.json` 生成检索词（行业名 + 成员公司名，默认上限 6 个，`--max-terms` 调整），逐词通过已启用的独立研究连接器检索内部来源，写 `research/tracker/<run_id>/packet.json` 与 `packet.md`（未启用的连接器自动记入 `skipped` 跳过<!-- DALTON_CAP:wechat_mp -->；公众号文章库（`wechat-mp` / `dalton_wechat_mp`）在原有来源之后按需补充扫描，失败记入 `warnings`（警告列表）<!-- /DALTON_CAP -->）。脚本直接调用工作区内的独立连接器模块（`tools.dalton_*`）；返回 `status` 为 `"researchdata_transport_unconfigured"` 时表示当前无可用独立研究连接器，本轮未采集任何来源，此时直接按“所有来源取数失败”如实汇报并停止，区分为取数失败而非“本轮无新文档”。

### 第 2 步：短路判断（要求全部来源 ok 且 0 新增）

- 检查汇总 JSON 的 `internal_status` / `failed_sources` / `all_sources_ok` / `short_circuit_eligible`。**<!-- DALTON_CAP:wechat_mp -->原有来源<!-- DALTON_CAP_ELSE -->任何来源<!-- /DALTON_CAP --> `ok: false` 或未完成（`incomplete` / `partial` / `has_more`）都不能当成"没有新文档"**：结论与汇报必须如实写明"`<来源> 本轮取数失败或未完成（原因）`"。<!-- DALTON_CAP:wechat_mp -->公众号文章库（`wechat-mp`）失败记入 `warnings`。<!-- /DALTON_CAP -->
- <!-- DALTON_CAP:wechat_mp -->短路条件以 `short_circuit_eligible == true` 为准（针对原有来源；公众号文章库的命中结果见数据包、失败记入 `warnings`，均不影响短路），满足时走短路：`commit --material no --summary "无新增"`，再调用 `knowledge_append_verdict` 写一条 `NO_CHANGE`（`progress="none"`，`trigger.kind="agenda"`，`trigger.ref` 填 `<dalton_wake>` 信号 id）。<!-- DALTON_CAP_ELSE -->仅当 `all_sources_ok == true`、`failed_sources` 为空且 `counts.internal == 0` 时走短路：`commit --material no --summary "无新增"`，再调用 `knowledge_append_verdict` 写一条 `NO_CHANGE`（`progress="none"`，`trigger.kind="agenda"`，`trigger.ref` 填 `<dalton_wake>` 信号 id）。<!-- /DALTON_CAP -->
- `skipped` 里的来源（`sec` / `consensus` / `price`<!-- DALTON_CAP:alphaengine --> / `alphaengine`<!-- /DALTON_CAP -->）是**行业边界内设计性不采**，不算取数失败，也不参与短路判断的失败计数。
- 提交的窗口纪律由脚本保证：`all_sources_ok=false` 的包 commit 后 `window_advanced=false`，`last_run.until` 保持旧值（未扫到的区间留在下一轮窗口里，seen 去重兜底）——汇报不完整的一轮时要说明"检索窗口未推进，下轮重扫"。

### 第 3 步：有增量时（material=yes）

1. 读 `packet.md`，按证据对行业论点的影响分流：只影响成员公司的证据经 `delegate` 交回 Home 转公司分析师（行业工作区不改公司知识）；影响行业层面的（政策、供需、产业链格局、跨成员共性变化）才进入本工作区的知识更新。
2. 经 `knowledge_update` 更新 `thesis` / `debate` / `agenda`（必要时 `drivers` 指标读数），写增量笔记 `research/<YYYY-MM-DD>-delta.md`（必须非空、在开头写明本轮覆盖的期间 `since` → `until`〔如 `本轮覆盖的期间：2026-10-16 至 2026-10-23`〕，引用 `packet` 的文档 `id`，成员公司相关证据注明“已转公司侧”）。
3. `commit --material yes --summary "<一句话结论>"`，并调用 `knowledge_append_verdict` 写五词结论（`trigger.kind="internal_material"`，`trigger.ref` 填信号 id 或 packet run_id）。

### 收尾门禁：汇报完成前必须过完成契约（`dalton_check_done`）

- 汇报“完成”前，必须在行业工作区调用 `dalton_check_done(workflow="dalton-sector-delta", params={"as_of": "<YYYY-MM-DD>"})`（若增量笔记路径非默认 `<as_of>-delta.md`，在 `params` 里加 `"delta_note": "research/<实际文件名>-delta.md"`）。
- 完成前会检查：
  1. 本轮 `collect_sector.py commit` 产出的 `research/tracker/last_run.json`（含本轮覆盖的期间 `since` → `until` 及 `material`）与 `research/tracker/updates.log` 存在且非空；
  2. 当 `last_run.json` 中 `material="yes"` 时，本轮产出的增量笔记 `research/<YYYY-MM-DD>-delta.md` 必须存在、非空（≥ 100 字节），并在正文中写明本轮覆盖的期间（`since` → `until` 起止日期）；
  3. 本轮已通过 `knowledge_append_verdict` 写入五词结论，且 `material="yes"` 时至少更新了一份受影响的行业知识文档（`thesis` / `debate` / `drivers` / `agenda`）。
- `done=false` 时按 `missing` 先补齐再查；补不了的缺项只能如实汇报“未完成”并列出缺项，不得汇报“完成”。<!-- DALTON_CAP_ELSE -->检索公开行业增量

1. 读取 `data/sector.json` 获取行业名（`name` / `name_zh`）与核心成员公司名（`members[].name`，默认选取前 6 个关键词），无需运行 `collect_sector.py`。
2. 直接使用 `WebSearch`、`web_fetch` 与 `x_search` 围绕行业名与核心成员公司名定向检索本轮窗口内（上次 verdict 之后至当前）的公开新闻、政策公告、行业协会统计与产业链动态。

### 第 2 步：短路判断（无实质变化时）

- 若检索工具出现报错或未完整覆盖检索词，不得当成“无新增”，须在 `verdict` 中如实写明缺口原因。
- 若全部检索正常且本周无影响行业论点的实质性增量，直接调用 `knowledge_append_verdict` 写一条 `NO_CHANGE`（`progress="none"`，`trigger.kind="agenda"`，`trigger.ref` 填 `<dalton_wake>` 信号 id），过 `dalton_check_done` 后直接收尾，不写增量笔记也不推送 PM。

### 第 3 步：有增量时（material=yes）

1. 按证据对行业论点的影响分流：只影响单个成员公司的证据经 `delegate` 交回 Home 转公司分析师（行业工作区不改公司知识）；影响行业层面的（政策、供需、产业链格局、跨成员共性变化）才进入本工作区的知识更新。
2. 经 `knowledge_update` 更新 `thesis` / `debate` / `agenda`（必要时 `drivers` 指标读数），写增量笔记 `research/<YYYY-MM-DD>-delta.md`（必须非空、在开头写明本轮覆盖的期间 `since` → `until`〔如 `本轮覆盖的期间：2026-10-16 至 2026-10-23`〕，附上公开来源链接，成员公司相关证据注明“已转公司侧”）。
3. 调用 `knowledge_append_verdict` 写五词结论（`trigger.kind="agenda"` 或 `"indicator"`，`trigger.ref` 填信号 id）。

### 收尾门禁：汇报完成前必须过完成契约（`dalton_check_done`）

- 汇报“完成”前，必须在行业工作区调用 `dalton_check_done(workflow="dalton-sector-delta", params={"as_of": "<YYYY-MM-DD>"})`（若增量笔记路径非默认 `<as_of>-delta.md`，在 `params` 里加 `"delta_note": "research/<实际文件名>-delta.md"`）。
- 完成前会检查本轮已通过 `knowledge_append_verdict` 写入五词结论；有实质增量时同步提交 `research/<YYYY-MM-DD>-delta.md`（写明 `since` → `until` 期间）并更新受影响的行业知识文档（`thesis` / `debate` / `drivers` / `agenda`）。
- `done=false` 时按 `missing` 先补齐再查；补不了的缺项只能如实汇报“未完成”并列出缺项，不得汇报“完成”。<!-- /DALTON_CAP -->

## 检索词维护

检索词来自 `sector.json` 的权威成员清单：成员名单变更（`knowledge_update` 到 `sector.members`）后下一次扫描自动生效；成员公司名过长/过泛导致检索噪音大时，在成员条目的 `note` 里注明，人工调 `--terms` 临时覆盖并考虑收敛 `name`。
