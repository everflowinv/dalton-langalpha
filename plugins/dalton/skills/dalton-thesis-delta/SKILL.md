---
name: dalton-thesis-delta
description: "采集覆盖公司最新一致预期变化、新公告、内部研究库与卖方增量，对照现有知识层判断是否构成实质性变化，仅在有重要变化时写增量笔记并更新知识层。用于覆盖公司的日常增量跟踪或检查近期基本面有无边际变化；无实质变化时快速短路完成，有变化时需几分钟。"
command: dalton-thesis-delta
depends_on_skills: [dalton-conventions, dalton-model]
supersedes_upstream: [thesis-tracker, morning-note]
---

# Dalton 每日 Thesis 增量跟踪（`dalton-thesis-delta`）

Fund methodology: .agents/skills/dalton-conventions/SKILL.md — read before the first deliverable.
公司认知按 `.agents/skills/dalton-knowledge/SKILL.md` 的读序读（`agent.md` 托管块 → `thesis.md` → `debate.md` → 按需 `drivers.md`、`management.md`、`verdicts.md`、`agenda.md`）；收尾按 `.agents/skills/dalton-agenda/SKILL.md` 的三步。

## 目标与唤醒机制

每日对覆盖公司收一次“增量包”（一致预期快照与修正<!-- DALTON_CAP:company_wiki|guidepoint|funda_ai|sales_notes|tmtb|alphaengine -->、已启用的内部研究来源（<!-- DALTON_CAP:company_wiki -->`company-wiki`<!-- /DALTON_CAP --><!-- DALTON_CAP:company_wiki,guidepoint|company_wiki,funda_ai|company_wiki,sales_notes|company_wiki,tmtb|company_wiki,alphaengine --> / <!-- /DALTON_CAP --><!-- DALTON_CAP:guidepoint -->`guidepoint`<!-- /DALTON_CAP --><!-- DALTON_CAP:guidepoint,funda_ai|guidepoint,sales_notes|guidepoint,tmtb|guidepoint,alphaengine --> / <!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->`funda-ai`<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai,sales_notes|funda_ai,tmtb|funda_ai,alphaengine --> / <!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes -->`sales-notes`<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes,tmtb|sales_notes,alphaengine --> / <!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->`tmtb`<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb,alphaengine --> / <!-- /DALTON_CAP --><!-- DALTON_CAP:alphaengine -->`alphaengine`<!-- /DALTON_CAP -->）<!-- /DALTON_CAP --><!-- DALTON_CAP:wechat_mp -->与按需补充的可选来源 `wechat-mp`（公众号文章库）<!-- /DALTON_CAP -->、新 SEC filing、新闻与 X），判断相对现有知识层是否存在**重要变化（material change）**：
- **零成本预检与 `<dalton_wake>`**：<!-- DALTON_CAP:researchdata_bridge -->盘中 `watch` 自动任务不再查内部研究库（只查 `sec`、`cnhk`、`agenda`、`earnings` 四个需要及时发现的探针）；<!-- DALTON_CAP:wechat_mp -->原有<!-- DALTON_CAP:alphaengine -->六个<!-- DALTON_CAP_ELSE -->五个<!-- /DALTON_CAP -->内部研究来源由每日的 `dalton-thesis-delta`（`collect.py`）统一扫一次，并在其后按需补充扫描可选来源 `wechat-mp`（`dalton_wechat_mp` 公众号文章库，失败记入 `warnings`）<!-- DALTON_CAP_ELSE --><!-- DALTON_CAP:alphaengine -->六个<!-- DALTON_CAP_ELSE -->五个<!-- /DALTON_CAP -->内部研究来源全部由每日的 `dalton-thesis-delta`（`collect.py`）统一扫一次<!-- /DALTON_CAP -->。<!-- DALTON_CAP_ELSE -->盘中 `watch` 自动任务负责实时监测 `sec`、`agenda`、`earnings` 等即时探针，每日的 `dalton-thesis-delta` 直接通过公开数据源工具汇总最新公告、公开新闻、社交媒体与行情变化。<!-- /DALTON_CAP -->预检另有计划唤醒探针 `schedule` 与价格异动探针 `price`；无任何信号的轮次记 `skip`、花费为 0、不建线程。每日 cron（`dalton-<t>-delta.json`，北京时间 11:00；Core 周二至周六，Watch 周六）唤醒后线程首条上下文包含 `<dalton_wake>`（内含信号 `id`、`kind` 及详情）。
- **无重要变化不打扰 PM**：被唤醒后，若所有来源均取数成功<!-- DALTON_CAP:researchdata_bridge -->（`ok: true`）<!-- /DALTON_CAP -->且经判定不属于重要变化（`material=no`），只记一条 `NO_CHANGE` 结论<!-- DALTON_CAP:researchdata_bridge -->并调用 `commit --material no` 更新 `seen.json`<!-- /DALTON_CAP -->，**绝不向 PM 推送消息**。

---

## 四步执行流程

### 第 1 步：读取 `<dalton_wake>` 并<!-- DALTON_CAP:researchdata_bridge -->运行 `collect.py` 补齐增量包<!-- DALTON_CAP_ELSE -->采集公开增量信息<!-- /DALTON_CAP -->

1. 解析线程首条 `<dalton_wake>` 中的唤醒信号（记录信号 `id`、探针名 `probe` 与信号 `key`——唤醒块每行形如 `[P1][agenda] 摘要 (key=validation:V-001:2026-10-28, signal_id=…)`，后续将信号 `id` 写入 `verdict.trigger.ref`，并将探针名按下方对照表映射为 `verdict.schema.json` 允许的 `verdict.trigger.kind` 枚举值）：

| `<dalton_wake>` 探针名（`probe`）与信号子类型 | `verdict.trigger.kind`（必填枚举值） |
|---|---|
| `agenda`，key 以 `validation:` 开头（到期验证项） | `due_validation` |
| `agenda`，key 以 `pm_question:` 开头（PM 问题） | `pm_question` |
| `agenda`，key 以 `catalyst:`、`question:`、`action:` 开头（催化剂、开放问题、行动项） | `agenda` |
| `schedule`（定时唤醒） | `agenda` |
| `sec` | `filing` |
| `cnhk` | `filing` |
| `earnings` | `earnings` |
| `internal` | `internal_material` |
| `price` | `price_move` |
| 手动触发（无 `<dalton_wake>`） | `manual` |

   **先看本方模型**：运行 `python3 .agents/skills/dalton-model/scripts/model_status.py --workspace-dir . --latest-disclosed <最新已披露季度>`，记下输出，按 `.agents/skills/dalton-model/SKILL.md`「运行开头看模型是否落后」安排。返回的 `lagging`（模型实际值是否落后于最新已披露季度）为 `true`、且按该规则本轮需先做业绩后更新时，本轮按「有重要变化」处理：跳过下面的快速短路，第 2 步判 `material=yes`（业绩披露本身就是重要变化），在分支 A 第 0 项完成更新；更新未完成、本轮又没有其他重要变化时，回到无重要变化的处理：照常走 `material=no` 短路，写明「<最新已披露季度> 实际值待更新」并写一条模型待办。

<!-- DALTON_CAP:researchdata_bridge -->2. 运行采集脚本生成完整增量包（同时把本轮一致预期快照写入工作区 `data/consensus/<YYYY-MM-DD_HHMM>.json`）：

```bash
python3 .agents/skills/dalton-thesis-delta/scripts/collect.py collect \
  --ticker {TICKER} \
  --workspace-dir .<!-- DALTON_CAP:alphaengine --><!-- DALTON_CAP_ELSE --> \
  --no-ae<!-- /DALTON_CAP -->
```

<!-- DALTON_CAP:batch4_connectors -->   脚本优先经沙箱内已挂载的独立研究连接器模块（`tools.dalton_*`）取数。若返回 `"researchdata_transport_unconfigured"`，是配置错误（无可用连接器），本轮未采集任何来源：不要重试采集，按“所有来源取数失败”如实汇报并停下，严禁走短路分支或写成“本轮无新文档”。
<!-- DALTON_CAP_ELSE -->   脚本默认经沙箱内 PTC 包装模块（`tools.researchdata`，与 `ExecuteCode` 调 researchdata 同一模块）取数；`DALTON_RESEARCHDATA_URL` 只作 HTTP 桥覆盖。若返回 `"researchdata_transport_unconfigured"`，是配置错误（两条调用路都不可用），本轮未采集任何来源：不要重试采集，按“所有来源取数失败”如实汇报并停下，严禁走短路分支或写成“本轮无新文档”。
<!-- /DALTON_CAP -->
3. **快速短路分支（不读任何文档全文）**：
   - 检查 `collect.py` 返回的汇总 JSON 中的 `internal_status`、`failed_sources`、`all_sources_ok` 与 `short_circuit_eligible`：
   - **<!-- DALTON_CAP:wechat_mp -->原有来源<!-- DALTON_CAP_ELSE -->任何来源<!-- /DALTON_CAP --> `ok: false` 或标记为“未完成”（`incomplete: true` / `completed: false` / `has_more: true` / 状态为 `"partial"`，含 `company-wiki` 列表被截断或 `estimates` 一致预期失败/`partial`）都不能当成“没有新文档”**：当某个<!-- DALTON_CAP:wechat_mp -->原有<!-- /DALTON_CAP -->来源取数失败、列表被截断（如 `company-wiki` 提示有更多文档）、一致预期不全（`estimates` `error`/`partial`）或因翻满 5 页上限 / 预算中断而未扫完（`all_sources_ok == false` 或 `failed_sources` 非空）时，**严禁走“所有来源 0 新增 → 短路结束”的分支**；在本轮机器记录（`verdict` 与 `commit --summary`）里必须如实写明“`<来源> 本轮取数失败或未完成（原因）`”，**绝不能写成“本轮无新文档”“没有新信息”或“无新增”**。向 PM 回复的简短摘要不单设 `## 附注`，仅在缺口影响结论或扫描完整度时用一句直白中文点明原因；增量笔记中数据缺口和取数失败的披露位置，写作前先读 `.agents/skills/dalton-conventions/references/writing.md` §2 第 5 条与 `.agents/skills/dalton-conventions/references/evidence-and-sources.md` §7 并按其执行。<!-- DALTON_CAP:wechat_mp -->公众号文章库（`wechat-mp`）失败记入 `warnings`（警告列表）。<!-- /DALTON_CAP -->
   - <!-- DALTON_CAP:wechat_mp -->**短路判断以脚本输出的 `short_circuit_eligible == true` 为准**（要求原有来源含一致预期均 `ok: true`、完整扫完无 `incomplete` / `partial`<!-- DALTON_CAP:alphaengine --> 且 AlphaEngine 未跳过积压<!-- /DALTON_CAP -->、`auto_flags` 为空且原有来源 0 新增；<!-- DALTON_CAP:alphaengine -->发生积压跳跃时 `short_circuit_eligible` 为 `false`，须在 `commit --summary`、增量笔记附注或 `verdict` 中如实写明跳过的日期段；<!-- /DALTON_CAP -->公众号文章库的命中结果见数据包、失败记入 `warnings`，均不影响短路），满足时：<!-- DALTON_CAP_ELSE -->**短路判断要求所有来源（含一致预期）都 `ok: true` 且完整扫完（无 `incomplete` / `partial`<!-- DALTON_CAP:alphaengine -->，且 AlphaEngine 未跳过积压<!-- /DALTON_CAP -->），而且都是 `0` 新增**：仅当 `all_sources_ok == true`（所有来源 `ok: true` 且 `incomplete != true`，`failed_sources` 为空）、`auto_flags` 为空，且新内部文档（`counts.internal`<!-- DALTON_CAP:alphaengine --> + `counts.alphaengine`<!-- /DALTON_CAP -->）与新公告（`counts.sec`）均为 `0`（即 `short_circuit_eligible == true`<!-- DALTON_CAP:alphaengine -->；发生积压跳跃时 `short_circuit_eligible` 为 `false`，须在 `commit --summary`、增量笔记附注或 `verdict` 中如实写明跳过的日期段<!-- /DALTON_CAP -->）时：<!-- /DALTON_CAP -->
     1. **短路前必须核对价格与价带（不得跳过）**：采集提示没响不等于赔率没变——价格提示阈值（1 日 ±4% / 5 日 ±8%）和三情景价带是两回事，价格可以从 100 慢跌到 99，穿过已登记的 99.5 买点边界而全程不触发提示。**价格不在汇总 JSON 里**：先读汇总 JSON 的 `packet_json` 字段（指向 `research/tracker/<run_id>/packet.json`），打开该文件后读 `consensus.price.close`（最新收盘价）与 `consensus.price.as_of`（收盘日期），对照**上一版三情景价带**（先调用 `knowledge_read(doc="thesis")`，从返回的 `underwriting_summary` 赔率计算摘要中读取 `bear` / `base` / `bull` 三情景目标价格区间，并从 `content.house_view.entry_band` 读取买点价带；若 `thesis` 中 `underwriting` 存在但读不到 `underwriting_summary`，或摘要标了“下面的数字不能写进正文”，一律按“没有价带基准”处理并在 `commit --summary` 与结论里如实写明原因；若旧档 `thesis` 尚未写入 `underwriting`，则回退取最近一份写了赔率卡段的报告正文：`drafts/` 下多空备忘 `*-bullbear.md`、覆盖 memo、财报深评，或 `research/*-stock-move.md` 的收尾三问，按修改时间取最近一份；Bear / Base / Bull 三档价格区间端点与事先登记的买点价带即基准）：
        - 最新收盘价**越过了任一价带端点**（跌破 Bear 下沿、涨穿 Base / Bull 上沿，或进入买点价带）时，**不得走短路分支**：改按分支 A 处理（`material=yes`），`payoff_assessment` 填 `{"changed": true, "reason": "price_crossed_band"}`，并照分支 A 写增量笔记（当 `underwriting_summary` 标明“基准股价是否过期：是”时，照样拿价带比较，但在增量笔记和回复摘要/推送里必须明确写明“基准股价已过期，需要重估”，严禁使用“现在可以行动”的措辞）；
        - 该工作区还没有任何带赔率卡的报告（或 `underwriting` 存在但读不到摘要／摘要标了“不能写进正文”，均归为无价带基准）、`consensus.price` 取数失败（`consensus.price.error`）、或收盘价未越过任何端点时，才继续短路，`payoff_assessment` 填 `{"changed": false, "reason": "none"}`；无基准或取数失败时在 `commit --summary` 里如实写明（如"无价带基准，未比较"），不得写成"已比较、未变"。
     2. 直接执行提交：
        ```bash
        python3 .agents/skills/dalton-thesis-delta/scripts/collect.py commit \
          --workspace-dir . \
          --run-id {RUN_ID} \
          --material no \
          --summary "无新增"
        ```
     3. 调用 `knowledge_append_verdict` 写入一条 `NO_CHANGE`（`progress="none"`，`payoff_assessment` 按上一步核对结论填 `{"changed": false, "reason": "none"}`——穿过价带的情况已在上一步改走分支 A；`trigger.kind` 按上方对照表将 `<dalton_wake>` 探针名映射为合法枚举值，`trigger.ref` 填信号 id，`next_validation` 沿用当前最近待验证项）；
     4. **立即结束本轮任务，不读取任何文档全文，也不推送 PM**。<!-- DALTON_CAP_ELSE -->2. 直接使用公开工具收集本轮增量窗口内（上次 verdict 之后至当前）的最新公开信息，无需运行采集脚本：
   - **最新报价与涨跌幅**：调用行情与日 K 线工具获取最新收盘价、1 日及 5 日涨跌幅；
   - **法定公告**：美股调用 SEC 公告与 XBRL 报表工具检索新增 8-K / 10-Q / 10-K / 6-K / 20-F；港股与 A 股使用 `WebSearch` 检索披露易（`site:hkexnews.hk`）、巨潮资讯网与公司 IR 官网；
   - **公开新闻与市场动态**：调用 `WebSearch` 与 X 社媒检索工具查验本轮窗口内的公开卖方评级/目标价调整、重要媒体报道与管理层发言。
3. **快速短路检查**：
   - 若任一公开来源取数失败或未完成，不得当成“无新增”，必须在 `verdict` 中如实写明缺失来源与原因；
   - 若所有来源正常且无新增公告、无重大新闻/卖方评级变动、价格未触发单日 ≥4% 或 5 日 ≥8% 异动，则先调用 `knowledge_read(doc="thesis")` 核对最新收盘价是否越过 `underwriting_summary` 中的 `bear`/`base`/`bull` 价带端点或 `house_view.entry_band` 买点价带：
     - 若越过任一价带端点，转入分支 A（`material=yes`，`payoff_assessment={"changed": true, "reason": "price_crossed_band"}`）；
     - 若未越过（或尚无价带基准），调用 `knowledge_append_verdict` 写入一条 `NO_CHANGE`（`progress="none"`，`payoff_assessment={"changed": false, "reason": "none"}`），通过 `dalton_check_done` 后直接结束，不写增量笔记也不推送 PM。<!-- /DALTON_CAP -->

### 第 2 步：对照知识层与 `materiality.md` 判断是否重要

当第 1 步未短路时：
1. 按 `.agents/skills/dalton-knowledge/SKILL.md` 读序先读本工作区 `agent.md` 托管块、`thesis.md`、`debate.md`、`drivers.md`、`agenda.md` 及最近 `verdicts.md`；同时对照 `.agents/skills/dalton-knowledge/references/sector-signals.md` 核查本行业的高频领先信号是否出现新变化。
2. <!-- DALTON_CAP:researchdata_bridge -->读取 `research/tracker/<run_id>/packet.md` 及关联的新文档摘段/原文（若存在 `ok: false` 的来源或 packet 写明某来源**本轮未扫完**<!-- DALTON_CAP:alphaengine -->或**跳过积压**〔如 AlphaEngine 翻页预算用完，未扫完的日期下一轮从覆盖边界继续；单日因翻页预算用完被越过时，该日剩余文档只可能在之后的 3 天回看中再次查到；积压超限跳过旧日期段时，须在 `commit --summary` 与笔记 `## 附注` 中写明跳过的日期范围〕<!-- /DALTON_CAP -->，同步核实 `packet.md` / `internal_status` 中的原因并在机器记录 `verdict` 中如实登记；增量笔记中的缺口披露位置按 `.agents/skills/dalton-conventions/references/writing.md` §2 第 5 条执行）：
   - 一致预期（`deltas`）里的 `*_vs_last_pct` 已按真实财报期间（`period_end`）与上一份快照对齐：`period_alignment` 标 `rolled`（期间滚动，如 0q 从 3Q26 滚到 4Q26）或 `no_period_info` 的期间**不是**预期修正，不得当作上修/下修证据；标 `matched` 且带 `prev_key` 的是同一真实期间跨快照的真修正。<!-- DALTON_CAP_ELSE -->逐项核查第 1 步获取的新公告、公开新闻、公开预期变化与行情数据（若任一来源取数失败，在 `verdict` 与笔记缺口说明中如实登记，不得当作“无新信息”）：<!-- /DALTON_CAP -->
<!-- DALTON_CAP:batch4_connectors --><!-- DALTON_CAP:company_wiki|guidepoint|funda_ai|sales_notes|tmtb|alphaengine --><!-- DALTON_CAP:company_wiki|guidepoint|funda_ai|sales_notes|tmtb -->   - 内部库新文档（<!-- DALTON_CAP:company_wiki -->`company-wiki`<!-- /DALTON_CAP --><!-- DALTON_CAP:company_wiki,guidepoint|company_wiki,funda_ai|company_wiki,sales_notes|company_wiki,tmtb -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:guidepoint -->`guidepoint`<!-- /DALTON_CAP --><!-- DALTON_CAP:guidepoint,funda_ai|guidepoint,sales_notes|guidepoint,tmtb -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->`funda-ai`<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai,sales_notes|funda_ai,tmtb -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes -->`sales-notes`<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes,tmtb -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->`tmtb`<!-- /DALTON_CAP -->）：先读摘段，必要时通过 PTC <!-- DALTON_CAP:sales_notes|tmtb|funda_ai -->`dalton_research_all.read(document=...)`（或对应连接器 <!-- /DALTON_CAP --><!-- DALTON_CAP:company_wiki -->`dalton_company_wiki.read`<!-- /DALTON_CAP --><!-- DALTON_CAP:company_wiki,sales_notes|company_wiki,tmtb|company_wiki,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes -->`dalton_sales_notes.read`<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes,tmtb|sales_notes,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->`dalton_tmtb.read`<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->`dalton_funda_ai.read`<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes|tmtb|funda_ai -->）<!-- /DALTON_CAP -->读全文<!-- DALTON_CAP:guidepoint -->（**Guidepoint 例外：`dalton_guidepoint` 仅提供 `search_library` 问答摘录检索，无全文读取接口**；检索到的问答正文已在增量包该访谈条目的 `qa` 字段里，属于摘录而非完整访谈；`internal_status["guidepoint"]` 标注 `scope: "摘录检索，非全量"`，返回 0 条结果时应表述为“本轮检索未命中”，而非“Guidepoint 无新增”）<!-- /DALTON_CAP -->；<!-- /DALTON_CAP -->
<!-- DALTON_CAP:alphaengine -->   - AlphaEngine 新研报与机构会议纪要：先看摘要，挑带新数字（盈利预测修正、capex/费用、目标价/评级变化、核心 KPI 调查）的文档调用 `dalton_alphaengine.get_document(params={"doc_id": ..., "content_field": "auto", "offset": 0, "max_chars": 30000})` 读全文（每轮最多 3 篇；`doc_id` 必须原样传入完整字符串如 `"290001790954279_inst_134249"`，不得转整数或截断 `_inst_` 后缀；`content_field` 仅接受 `"auto"|"original_text"|"content"|"digest"|"digest_cn"|"main_point"|"question_answer"` 七个值——映射：摘要 → `digest`/`digest_cn`，要点 → `main_point`，问答 → `question_answer`，原文/转录 → `original_text`；当所选字段为空但返回 `warning` 与 `available_content_fields` 时，改读有字符数的合法字段如 `original_text`、`digest` 或 `question_answer`，同一分页序列必须固定同一 `content_field` 并按 `next_offset` 续读直到 `complete=true` 或 `next_offset` 为空、核对 `content_sha256`；遇配额或未登录即停并记录状态）；<!-- /DALTON_CAP --><!-- DALTON_CAP_ELSE -->   - 公开新闻与卖方动态：结合 `WebSearch`、公开网页抓取与社交媒体检索核查本轮窗口内的公开卖方评级/目标价调整、行业深度报道与市场讨论，挑带新数字（盈利预测修正、capex/费用、目标价/评级变化、核心 KPI 调查）的关键报道读取全文；<!-- /DALTON_CAP -->
   - SEC / 港股与 A 股新公告：若当日 `dalton-filing-review` 或 `dalton-earnings-flash` 已经在 `verdicts.md` 写过同一份公告的结论，直接引用，不重复拆解；否则美股读取对应 SEC Item 或附件，港股与 A 股<!-- DALTON_CAP:cn_hk -->调用 `dalton_cnhk.filings(ticker=CODE_5_OR_6, start=..., end=..., limit=20)` 读取巨潮法定公告原文（港股未覆盖时用 `WebSearch` 查披露易 `site:hkexnews.hk` 原文链接），并可调用 `dalton_cnhk.ask(query=..., limit=20)` 辅助核查资金流、两融、回购或股东变动（平台财务表仅作初值，核心数字回公告核实）<!-- DALTON_CAP_ELSE -->通过 `WebSearch` 与公开网页读取检索港交所披露易 `site:hkexnews.hk`、巨潮资讯网及公司 IR 官网法定公告原文核实核心数字与回购/股东变动<!-- /DALTON_CAP -->。<!-- DALTON_CAP:wechat_mp -->
   - 公众号文章库（可选来源 `wechat-mp`，按需补充）：完成以上原有来源核查后，若增量含 `wechat-mp` 条目，可按需调用 `dalton_wechat_mp.read`<!-- DALTON_CAP:research_all -->（或 `dalton_research_all.read`）<!-- /DALTON_CAP -->读全文，引用与来源口径见 `.agents/skills/dalton-conventions/references/evidence-and-sources.md`。<!-- /DALTON_CAP -->
3. 严格按 `.agents/skills/dalton-thesis-delta/references/materiality.md` 的十条标准判定本轮是否为**重要变化（`material=yes`）**：
<!-- DALTON_CAP_ELSE --><!-- DALTON_CAP:company_wiki|guidepoint|funda_ai|sales_notes|tmtb|alphaengine --><!-- DALTON_CAP:company_wiki|guidepoint|funda_ai|sales_notes|tmtb -->   - 内部库新文档（<!-- DALTON_CAP:company_wiki -->`company-wiki`<!-- /DALTON_CAP --><!-- DALTON_CAP:company_wiki,guidepoint|company_wiki,funda_ai|company_wiki,sales_notes|company_wiki,tmtb -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:guidepoint -->`guidepoint`<!-- /DALTON_CAP --><!-- DALTON_CAP:guidepoint,funda_ai|guidepoint,sales_notes|guidepoint,tmtb -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->`funda-ai`<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai,sales_notes|funda_ai,tmtb -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes -->`sales-notes`<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes,tmtb -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->`tmtb`<!-- /DALTON_CAP -->）：先读摘段，必要时通过 PTC <!-- DALTON_CAP:sales_notes|tmtb|funda_ai -->`dalton_research_all.read(document=...)`（或对应连接器 <!-- /DALTON_CAP --><!-- DALTON_CAP:company_wiki -->`dalton_company_wiki.read`<!-- /DALTON_CAP --><!-- DALTON_CAP:company_wiki,sales_notes|company_wiki,tmtb|company_wiki,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes -->`dalton_sales_notes.read`<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes,tmtb|sales_notes,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb -->`dalton_tmtb.read`<!-- /DALTON_CAP --><!-- DALTON_CAP:tmtb,funda_ai -->、<!-- /DALTON_CAP --><!-- DALTON_CAP:funda_ai -->`dalton_funda_ai.read`<!-- /DALTON_CAP --><!-- DALTON_CAP:sales_notes|tmtb|funda_ai -->）<!-- /DALTON_CAP -->读全文<!-- DALTON_CAP:guidepoint -->（**Guidepoint 例外：`dalton_guidepoint` 仅提供 `search_library` 问答摘录检索，无全文读取接口**；检索到的问答正文已在增量包该访谈条目的 `qa` 字段里，属于摘录而非完整访谈；`internal_status["guidepoint"]` 标注 `scope: "摘录检索，非全量"`，返回 0 条结果时应表述为“本轮检索未命中”，而非“Guidepoint 无新增”）<!-- /DALTON_CAP -->；<!-- /DALTON_CAP -->
<!-- DALTON_CAP:alphaengine -->   - AlphaEngine 新研报与机构会议纪要：先看摘要，挑带新数字（盈利预测修正、capex/费用、目标价/评级变化、核心 KPI 调查）的文档调用 `researchdata.research(route="alphaengine", operation="get_document", params={"doc_id": ..., "content_field": "auto", "offset": 0, "max_chars": 30000})` 读全文（每轮最多 3 篇；`doc_id` 必须原样传入完整字符串如 `"290001790954279_inst_134249"`，不得转整数或截断 `_inst_` 后缀；`content_field` 仅接受 `"auto"|"original_text"|"content"|"digest"|"digest_cn"|"main_point"|"question_answer"` 七个值——映射：摘要 → `digest`/`digest_cn`，要点 → `main_point`，问答 → `question_answer`，原文/转录 → `original_text`；当所选字段为空但返回 `warning` 与 `available_content_fields` 时，改读有字符数的合法字段如 `original_text`、`digest` 或 `question_answer`，同一分页序列必须固定同一 `content_field` 并按 `next_offset` 续读直到 `complete=true` 或 `next_offset` 为空、核对 `content_sha256`；遇配额或未登录即停并记录状态）；<!-- /DALTON_CAP --><!-- DALTON_CAP_ELSE -->   - 公开新闻与卖方动态：结合 `WebSearch`、公开网页抓取与社交媒体检索核查本轮窗口内的公开卖方评级/目标价调整、行业深度报道与市场讨论，挑带新数字（盈利预测修正、capex/费用、目标价/评级变化、核心 KPI 调查）的关键报道读取全文；<!-- /DALTON_CAP -->
   - SEC / 港股与 A 股新公告：若当日 `dalton-filing-review` 或 `dalton-earnings-flash` 已经在 `verdicts.md` 写过同一份公告的结论，直接引用，不重复拆解；否则美股读取对应 SEC Item 或附件，港股与 A 股<!-- DALTON_CAP:researchdata_bridge -->调用 `researchdata.finance(route="cn-hk", operation="filings", ticker=CODE_5_OR_6, start=..., end=..., limit=20)` 读取巨潮法定公告原文（港股未覆盖时用 `WebSearch` 查披露易 `site:hkexnews.hk` 原文链接），并可调用 `researchdata.finance(route="cn-hk", operation="ask", query=..., limit=20)` 辅助核查资金流、两融、回购或股东变动（平台财务表仅作初值，核心数字回公告核实）<!-- DALTON_CAP_ELSE -->通过 `WebSearch` 与公开网页读取检索港交所披露易 `site:hkexnews.hk`、巨潮资讯网及公司 IR 官网法定公告原文核实核心数字与回购/股东变动<!-- /DALTON_CAP -->。<!-- DALTON_CAP:wechat_mp -->
   - 公众号文章库（可选来源 `wechat-mp`，按需补充）：完成以上原有来源核查后，若增量含 `wechat-mp` 条目，可按需调用 `dalton_wechat_mp.read`<!-- DALTON_CAP:research_all -->（或 `dalton_research_all.read`）<!-- /DALTON_CAP -->读全文，引用与来源口径见 `.agents/skills/dalton-conventions/references/evidence-and-sources.md`。<!-- /DALTON_CAP -->
3. 严格按 `.agents/skills/dalton-thesis-delta/references/materiality.md` 的十条标准判定本轮是否为**重要变化（`material=yes`）**：
<!-- /DALTON_CAP -->   - **重要（任一命中即 `material=yes`）**：
     1. 自动提示命中下一财年 EPS、下一财年/下一季收入或目标价均值变化阈值，且经核查非单纯口径噪音；
     2. 主要券商评级变化、目标价变动 ≥10%，或下一财年 EPS / 费用 / capex 预测发生实质调整，且不在已有观点池中；
     3. 公司事实变化：业绩、指引、8-K 重大事项、融资（股权/可转债/大额发债）、管理层新表态、金额重大的法律或监管事项或时间表变化；
     4. 某条 `debate` 的当前倾向或置信度发生改变，或浮现新分歧；
     5. 某个核心 KPI 越过 `data/thesis.json`（`thesis.md`）中的确认、警告或证伪阈值；
     6. 买方持仓、拥挤度或 whisper 发生明显变化<!-- DALTON_CAP:sales_notes|tmtb -->（来自 `dalton_sales_notes` 或 `dalton_tmtb`）<!-- DALTON_CAP_ELSE -->（来自主流公开机构点评或市场共识报道）<!-- /DALTON_CAP -->；
     7. 催化剂新增、改期或取消；
     8. 两个互不相关的专业 X 账号提出同一个新基本面论据，或 X 上的新数据点被第二个独立来源证实；
     9. 价格自动提示命中（单日 ≥4% 或 5 日 ≥8%）并找到基本面/事件原因（若价格触发任务已跑过 `/dalton-stock-move`，直接引用其结论，不重复归因）；
     10. 财报 8-K（Item 2.02）首次出现总是重要（若 `/dalton-earnings-flash` 已跑，引用其结论并聚焦卖方修正）。
   - **不重要（`material=no`）**：已有观点的重复转述、单条孤立 X 帖、泛泛的常规财报前瞻、小券商微调目标价且无新论据。

### 第 3 步：分支处理（更新知识层 / 写增量笔记 / 决定是否推送）

#### 分支 A：存在重要变化（`material=yes`）
0. **模型落后时先更新模型**：第 1 步按 `.agents/skills/dalton-model/SKILL.md`「运行开头看模型是否落后」需要先做业绩后更新时，先完成更新并登记新版本，再用新版本的数字写下面的增量笔记；更新未完成时按同一条规则处理。
1. **撰写增量笔记**：按 `.agents/skills/dalton-thesis-delta/templates/delta.md` 写入 `research/<YYYY-MM-DD>-delta.md`（日期统一用**美东业务日**——本轮运行开始时的美东日历日，与 `dalton_check_done` 口径一致）。写作前先读 `.agents/skills/dalton-conventions/references/writing.md` §2 与 `.agents/skills/dalton-conventions/references/event-verdicts.md` §1 并按其执行，以正文可读性规范和中文事件五词写清变化、一手与卖方证据、受影响支柱或分歧的具体内容及下一项验证。
   - **笔记正文必须回答一问（线性还是切换）**：这次是沿着旧叙事线性演进，还是叙事 / 倍数 regime（市场给这类资产的定价规则）可能在切换？答"可能在切换"时，必须点名是哪一个触发器、指向哪个方向（升级 / 降级），以及需要什么证据来确认（写作前先读 `.agents/skills/dalton-conventions/references/nonlinear.md` 并按其执行；若涉及赔率、情景或市场预期变化，同步更新 `thesis.underwriting`、`thesis.house_view` 与 `thesis.market_view`）。
   - **本方模型一节**：按模板「本方模型」一行写本方模型的版本、实际值到哪个季度和关键数字，数字分来源标注（本方模型、一致预期、一致预期倒推、本轮估算），写法见 `.agents/skills/dalton-conventions/references/model-standards.md`「本方数字与来源标注」。本轮新信息改了某个驱动假设时，按 `.agents/skills/dalton-model/SKILL.md`「定点修改（只改驱动假设格）」改模型，笔记里写「本轮更新模型 v02 → v03：驱动 A 由 a1 到 a2；FY2027 EPS 由 x1 到 x2；与一致预期差异由 d1 到 d2，理由……」；未完成时沿用现有数字，写一句「模型待更新：……」，并在议程写一条模型待办。本轮已在第 0 项完成业绩后更新时，同一批新信息已经写进新版本，直接引用该新版本即可。
   - **反论点漂移自检（逐条标“有 / 无”）**：出现重要变化时，在增量笔记中按 `.agents/skills/dalton-earnings-deep/references/calibration.md` §二.5 的五种漂移模式逐条核对，并补查两项日常增量专有陷阱——① 选择性忽略与当前立场相左的新证据；② 核心假设已改却仍沿用旧目标价或旧估值倍数。
2. **更新知识层**：调用 `knowledge_update` 更新受影响的文档（`thesis`〔含 `underwriting` 三情景赔率卡、`house_view` 方向/行动分类/限制变量/改判条件、`market_view` 市场预期观察；改支柱状态时按 `.agents/skills/dalton-knowledge/SKILL.md` §3.1 对齐支柱与合成状态；改 `thesis` 时先 `dry_run=True` 看赔率计算摘要，再正式写入〕/ `debate` / `drivers` / `management`）。
3. **追加事件结论**：调用 `knowledge_append_verdict` 写入五词结论（`THESIS_STRENGTHENED` / `THESIS_WEAKENED` / `THESIS_BROKEN` / `NEW_THESIS` 或有实质新证据但维持原判的 `NO_CHANGE` + `progress="some"`（彻底解答问题时填 `"resolved"`）；`trigger.kind` 按第 1 步对照表与变化主要来源填 `consensus_change`、`internal_material`、`filing`、`earnings`、`indicator`、`price_move`、`due_validation`、`pm_question`、`agenda` 或 `manual`，`trigger.ref` 填 `<dalton_wake>` 信号 id）。
   - **`payoff_assessment` 必填**（本技能每条 `verdict` 都要带；完整细则见 `.agents/skills/dalton-conventions/references/event-verdicts.md` §5）：对照上一版三情景价带与所需胜率，回答"本轮增量之后，当前价格下的赔率变了吗"（尚无历史三情景基准，或 `underwriting` 存在但读不到摘要／摘要标了“不能写进正文”时，均按“没有价带基准”处理并如实写明，填 `{"changed": false, "reason": "none"}`；当摘要标明基准股价已过期时，照样拿价带比较，但在增量笔记和回复摘要/推送里写明“基准股价已过期，需要重估”，不用“现在可以行动”的措辞）。赔率没变（或仅因股价在原价带内波动产生差额、未触发下列五种情形之一）填 `{"changed": false, "reason": "none"}`；赔率变了填 `{"changed": true, "reason": "<枚举值>"}`，按主因五选一——`"price_crossed_band"`（我们的三情景假设未改，单纯股价越过上一版三情景或买点价带端点）、`"scenario_revised"`（我们依据本轮新证据重算并调整了三情景的 EPS 或估值倍数假设）、`"expectations_migrated"`（我们的三情景假设未改，但 Street consensus 或买方 bogey 明显上移或下移）、`"catalyst_expired"`（支撑该笔投资的催化剂已兑现、落空或过期，进入催化剂真空期）、`"protection_failed"`（生存、价值或路径任一下行保护条件失效）。论点没变但赔率变了时，`verdict` 仍填 `"NO_CHANGE"`、赔率变化只写进 `payoff_assessment`，不得把 `verdict` 改写成 `"THESIS_STRENGTHENED"` 等论点变化枚举。
4. **回复摘要、升级触发与后续路由**：最后一条回复写不超过 10 行的精炼中文摘要（常规 delta 任务不发私信推送，PM 在对话里看到它；写作前先读 `.agents/skills/dalton-conventions/references/writing.md` §2 与 `.agents/skills/dalton-conventions/references/event-verdicts.md` §1 并按其执行，判断先行，写明中文五词结论、变化核心事实与带期间数字、受影响支柱或分歧的具体内容及下一项验证）。若本轮命中任一核心支柱证伪阈值或 `aggregate_status` 降至 `impaired` / `broken`，在回复首行显式标出【需 PM 复核】并给出具体行动建议。同时写明下一步技能路由：需重做多空重构或重覆走 `dalton-bullbear` 或 `dalton-full-coverage`，带日期触发项入账走 `dalton-agenda`；模型改动在本轮完成或写成模型待办。

#### 分支 B：无重要变化（`material=no`）
1. **只记结论**：调用 `knowledge_append_verdict` 写入一条 `NO_CHANGE`（`progress="none"`；`payoff_assessment`：若股价越过上一版三情景或买点价带填 `{"changed": true, "reason": "price_crossed_band"}`，若催化剂到期填 `{"changed": true, "reason": "catalyst_expired"}`，其余情况填 `{"changed": false, "reason": "none"}`；`trigger.kind` 按第 1 步对照表映射，`trigger.ref` 填唤醒信号 id）。
2. **不写增量笔记，不推送 PM**。

### 第 4 步：<!-- DALTON_CAP:researchdata_bridge -->提交状态（`commit`）与<!-- /DALTON_CAP -->关闭到期验证项

<!-- DALTON_CAP:researchdata_bridge -->1. **必须执行 `commit`**（无论 `material=yes` 还是 `no`），把本轮所有新文档、公告和 X 帖子 id 记入 `research/tracker/seen.json`，更新 `last_run.json` 与 `updates.log`：

```bash
python3 .agents/skills/dalton-thesis-delta/scripts/collect.py commit \
  --workspace-dir . \
  --run-id {RUN_ID} \
  --material {yes|no} \
  --summary "{一句话结论摘要}"
```

> **强约束**：`seen.json` 只在 `commit` 成功时更新；若 `collect` 或中途分析失败，绝不能提前把未审阅的文档标为已见，确保下一轮自动重取。

2. <!-- DALTON_CAP_ELSE -->1. <!-- /DALTON_CAP -->**议程验证项闭环**：检查 `agenda.md` 中已到期或本轮已获解答的验证项（`V-...`），在第 3 步同一次 `knowledge_append_verdict` 调用的 `agenda_ops` 参数中将其关闭（`{"op":"set","path":"/next_validations/V-xxx/status","value":"done"}`），并把新的待验证事项入列。注意：verdict 的 `next_validation` 只写下一项要看什么，不会关闭任何验证项。

### 收尾门禁：汇报完成前必须过完成契约（`dalton_check_done`）

- <!-- DALTON_CAP:researchdata_bridge -->第 4 步 `commit` 成功后（无论 `material=yes` 还是 `no`，含第 1 步的快速短路分支），结束本轮前调用 `dalton_check_done(workflow="dalton-thesis-delta", params={"ticker": ..., "as_of": "<本轮美东业务日 YYYY-MM-DD，与增量笔记文件名一致>"})`；若笔记文件名日期与 `as_of` 不同（如跨了美东零点），再加 `"delta_note": "<本轮实际写入的笔记路径>"` 显式指给契约。
- 契约按 `research/tracker/last_run.json` 判定：它须为本轮 `commit` 写入；`material=yes` 时还要求 `research/<本轮日期>-delta.md` 增量笔记（按本轮运行开始时间核对新近度；也接受本轮实际写入的同目录 `*-delta.md` 或 params 里显式给的 `delta_note` 路径），以及 `thesis`/`debate`/`drivers`/`management`/`models` 至少一份本轮 `knowledge_update` 新版本（只登记了新模型版本也算）；`material=no` 时没有增量笔记是合法结果。两种情况都要求本轮 `verdict` 已写且带 `payoff_assessment`（契约只看本轮最新一条）。
- `done=false` 时按 `missing` 先补齐再查（`commit` 未落盘就重跑 `commit`、增量笔记缺失就补写、`verdict` 未写或缺少 `payoff_assessment` 就按分支 A 第 3 点填法调用 `knowledge_append_verdict` **再追加一条**带 `payoff_assessment` 的 `verdict`、知识层缺本轮更新就 `knowledge_update`）；补不了的缺项只能汇报“未完成”并列出缺项与原因，不得汇报“完成”。<!-- DALTON_CAP_ELSE -->无论 `material=yes` 还是 `no`（含第 1 步的快速短路分支），结束本轮前调用 `dalton_check_done(workflow="dalton-thesis-delta", params={"ticker": ..., "as_of": "<本轮美东业务日 YYYY-MM-DD，与增量笔记文件名一致>"})`；若笔记文件名日期与 `as_of` 不同，再加 `"delta_note": "<本轮实际写入的笔记路径>"`。
- 两种情况都要求本轮 `verdict` 已写且带 `payoff_assessment`；`material=yes` 时还应同步写入 `research/<本轮日期>-delta.md` 增量笔记并更新受影响的 `thesis`/`debate`/`drivers`/`management`（或登记新模型版本 `models`）。
- `done=false` 时按 `missing` 先补齐再查；补不了的缺项只能汇报“未完成”并列出缺项与原因，不得汇报“完成”。<!-- /DALTON_CAP -->
