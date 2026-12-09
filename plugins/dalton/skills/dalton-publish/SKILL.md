---
name: dalton-publish
description: "执行研究草稿的数字核验（check_draft）及正式发布流程（publish_report：数字核验、跨模型家族独立审稿、PM 审批与不可变归档）。研究成稿准备数字核验或提交正式发布时使用；视审稿轮次需数分钟。"
command: dalton-publish
depends_on_skills: [dalton-conventions]
---

# Dalton 发布治理与数字核验（Publication Governance）

Fund methodology: .agents/skills/dalton-conventions/SKILL.md — read before the first deliverable.

在 Dalton 工作流中，**草稿期只生成反馈、不阻断交付，正式发布时统一把关**。日常研究笔记放 `research/`，准备正式发布的报告先写在 `drafts/<slug>.md`，经 `check_draft` 数字核验无误后，调用 `publish_report` 走"数字核验 → 跨家族独立审稿 → PM 审批 → 不可变归档（`published/` + 数据库）"。

## 1. 数字写作与引用约定（确保可核验）

正文中一律使用阿拉伯数字（用 `500 亿` 而不用汉字数字）。含事实数字的句子在**句末**（句号或分号前）标注 `[引用N]`，同句事实数字共享该组引用；同一来源可沿用同一编号；同句有多个底表（`f:`）或模型（`model:`）数字时在句末并列编号（如 `[引用2][引用3]`）；报告末尾合并为单一 `## 引用` 节逐行列出对应关系（表格逐格标注，整表同源时用首格为 `来源` 的来源行；完整写作细则见 `dalton-conventions/references/writing.md` §4、§6）：

```markdown
3Q26 广告收入 512 亿美元，同比 +21% [引用1]；我们的 FY26 EPS（每股收益）预测 28.40 美元，高于卖方一致预期 27.10 美元 [引用2][引用3]。

## 引用
[引用1]: evidence:E-20261030-01 （法定财报｜Meta Platforms｜3Q26 10-Q｜2026-10-30）
[引用2]: model:model/META-model-v13.xlsx!Model!H42 （本方模型｜FY26 EPS 预测｜2026-10-30）
[引用3]: prov:3f6c9a12-0000-0000-0000-000000000001 （卖方一致预期｜Yahoo Finance｜2026-10-28）
```

四种合法引用目标（写在 `## 引用` 每行冒号后的第一段，括号内附可读来源说明；多空讨论股东回报支线使用 `[回报引用N]`，同样列入文末 `## 引用`）：
1. `evidence:<E-id>`：指向 `data/thesis.json` 证据台账中的条目（推荐先将核心财报/电话会数字入账）。
2. `model:<path>!<Sheet>!<Cell>`（分隔符 `!` 与 `#` 均支持）：指向 `data/models.json` 已登记且 `recalculated=true`（已重算）的模型单元格。**目标价、IRR（内部收益率）、三情景收益必须指向模型单元格**。
3. `prov:<provenance_record_id>`：指向本工作区线程的来源记录（provenance）。**凡是标注为"一致预期 / consensus"的数字，必须指向一致预期接口记录（provider 前缀 `estimates:` 或 `yf_analysis`，或 identity `street_estimate`）**。
4. `f:<id>`：指向 `attachments` 中 `role="facts"` 附件（如 `drafts/<slug>.facts.md`）内 `<!-- FACTS-LEDGER -->` 表格的对应行，数字核验会继续核验该行的 `ref`。

豁免规则：
- 引用块（`> ...`）中管理层原话里的数字自动豁免；
- 显式带 `〔示意〕`、`[示意]`、`（示意）`、`〔假设〕`、`[假设]`、`（假设）`、`〔估计〕`、`[估计]`、`（估计）`、`〔举例〕`、`[举例]`、`（举例）` 标记的句子自动豁免；写作时须将带 `[假设]` 等标记的句子与包含事实数字的句子**分开写在不同的行**，不在同一行混写假设数字与事实数字。

## 2. 数字核验（`check_draft`）与两轮语言审查

写完 `drafts/<slug>.md` 后，先调用 `check_draft(draft_path="drafts/<slug>.md")`：
- 生成数字核验报告 `drafts/<slug>.audit.md`，按「已核实 / 冲突 / 未核实 / 不需核实」统计，按行号列出未核实与冲突数字及原因分类：`unverified`（未核实，无来源）、`source_conflict`（数值与来源冲突，超容差）、`no_source_found`（未找到匹配来源），另有「未能判断」单独一节交由 PM 决定（不自动拦截）；
- 生成带标注副本 `drafts/<slug>.annotated.md`（未核实与冲突数字标为 `**27.10 美元**⟨未核实⟩`）；
- **工具返回核验摘要和报告路径，打开报告查看核验状态与各项数量**：日常交付（研究结论、回答、内部报告）可在明确列出未核实与冲突项后交付；**正式发布（`publish_report`）必须先把 `unverified`（未核实）与 `contradicted`（冲突，原因 `source_conflict`）清零**（`uncertain`〔未能判断〕不自动拦截，交由 PM 决定）；
- 根据 `.audit.md` 补齐句末 `[引用N]` 与文末 `## 引用` 条目，或修正数字，直到 `unverified`（未核实）与 `contradicted`（冲突）降为 0（正式发布的硬门槛；日常交付达不到时按上一条列明）。

正式发布的稿子必须完成两轮语言审查（`check_language`，只标问题；中间产物不审）：
1. **第 1 轮（初稿）**：初稿写完、`check_draft` 完成初稿数字核验后，调用 `check_language(draft_path="drafts/<slug>.md", round=1)`，读 `drafts/<slug>.md.language.md` 清单并逐条修改草稿（只改语言表达，不动事实、数字、术语、引用编号与判断强度）。
2. **第 2 轮（终稿）**：内容修订（含审稿 `must_fix`〔必改项〕修改）全部完成后、最后一次提交 `publish_report` 之前，调用 `check_language(round=2)` 并按清单完成终稿语言修改；草稿有改动就再调用一次 `check_language(round=2)` 对终稿复核（记录追加在同一 `drafts/<slug>.md.language.json`），然后重跑 `check_draft` 并提交 `publish_report`——审稿与数字核验都绑定终稿哈希，语言修改不能发生在其后。
3. 草稿来自已跑完两轮审查的 workflow（initial-coverage、full-coverage、earnings-deep-update、topic-research、bullbear-doc、dalton-earnings-preview、dalton-call）且未再改动时，`<草稿>.language.json` 已随草稿存在，不必重跑；改过稿就按上一条补第 2 轮复核。
4. 发布稿之外的给人读的 .md 笔记（research/ 检索与对账笔记等）同样各审两轮：第 1 轮审完按清单改，第 2 轮复核，改过就再跑一次 round=2 确认；json/xlsx 等机器文件、bg_data/、data/、lenses_work/、model_dump/、知识层渲染文件与 .audit/.annotated/.language 侧车不审。
5. `check_language` 返回错误（模型不可用、超时）时不写侧车、不算通过：重试或如实汇报未完成，不得跳过发布门禁。

## 3. 正式发布：`publish_report(...)`

草稿定稿且 `check_draft` 中未核实（`unverified`）与冲突（`contradicted`）均为 0 即可提交（未能判断的数字交由 PM 决定）：
1. **数字核验**：仍有未核实（`unverified`）或冲突（`contradicted`）数字时返回 `audit_failed`，按 `.audit.md` 修正后重新调用。
2. **独立审稿（`dalton-reviewer`）**：服务端自动选择与作者不同模型家族的审稿人，按 `dalton-reviewer` 规范逐项覆盖 1–9 项检查并输出审稿结论（`verdict` 三值：`pass`〔通过，进入 PM 审批〕、`revise`〔需修订〕、`block`〔不得发布〕）。结论为 `revise` 时返回 `review_revise`，按 `must_fix`（必改项）修改草稿后再次调用（`nice_to_have`〔可选改进项〕可酌情采纳）；结论为 `block` 时同样停在 `review_revise` 状态，属于事实错误、数字对不上或结论缺乏证据支撑等常规修订解决不了的问题，停止发布、向 PM 说明，等人工处理后再重新提交（不传 `request_id`〔发布请求编号〕）；审稿服务不可用时返回 `review_unavailable`，草稿保留在 `drafts/`，并在 `agenda.json` 登记 `pm_handoffs`。
3. **PM 审批**：
   - 在交互线程中弹出审批卡（`ToolApprovalCard`）；
   - 在自动任务（unattended）运行中不弹 interrupt，状态停在 `awaiting_pm` 并写入 `agenda.pm_handoffs`，待 PM 在交互线程中指示批准时传入 `request_id` 完成发布。
4. **不可变归档**：批准后写入 `published/<YYYY-MM-DD>-<slug>.md`（及 `.xlsx`）、写入 `dalton_publications` 与 `dalton_publication_files`，并在 `updates_thesis=True` 时更新 `thesis.official` 与 `published/INDEX.md`。`published/` 下的文件一旦生成绝不改写。

## 4. 收尾门禁：汇报完成前必须过完成契约（`dalton_check_done`）

- 汇报“发布完成”或“已提交、停在 `awaiting_pm`”之前，必须调用 `dalton_check_done(workflow="dalton-publish", params={"draft_path": "<本稿草稿路径，如 drafts/2026-10-23-call-META.md>", "slug": "<本稿 slug，如 call-META>", "as_of": "<发布日期 YYYY-MM-DD>"})`。`draft_path` 按草稿实际路径传（草稿名通常带日期前缀），`slug` 只用来拼归档路径 `published/<as_of>-<slug>.md`，两者不要混用。
- 契约要求：`draft_path` 指向的草稿及 `check_draft` 生成的侧车（同目录同名，后缀换成 `.annotated.md`、`.audit.md`），且侧车记录的草稿哈希与当前稿一致；`<draft_path>.language.json` 含第 1、2 轮语言审查且最后一条第 2 轮的哈希与当前稿一致；发布状态二选一——`published/<as_of>-<slug>.md` 已归档，或本工作区有该草稿（`draft_path`，相对/`./`/工作区内绝对路径均可）的 `awaiting_pm` 发布请求。
- `done=false` 时按 `missing` 先补齐再查：侧车缺失就对当前稿重跑 `check_draft`；**侧车记录的草稿哈希与当前稿不一致（check_draft 用的是旧草稿）必须对最终稿重跑 `check_draft`**；语言审查缺轮次就按第 2 节补跑 `check_language`（第 2 轮哈希对不上就对终稿再跑一次 round=2 复核）；既无归档也无 `awaiting_pm` 请求就按第 3 节调用 `publish_report` 并处理其返回（`audit_failed` 按工具返回的核验反馈修正后重提，结论为 `revise` 的 `review_revise` 按 `must_fix` 修订后重提；结论为 `block` 时停止发布、草稿留在 `drafts/`，向 PM 说明原因并汇报“未完成”（待人工处理后再重新提交，不传 `request_id`）；`review_unavailable` 时草稿留在 `drafts/`，汇报“未完成”并说明原因）；补不了的缺项只能汇报“未完成”并列出缺项与原因，不得汇报“完成”。
