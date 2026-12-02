---
name: dalton-publish
description: "执行研究草稿的数字与来源脚注核验（check_draft）及正式发布流程（publish_report：数字核验、跨模型家族独立审稿、PM 审批与不可变归档）。研究成稿准备自检或提交正式发布时使用；视审稿轮次需数分钟。"
---

# Dalton 发布治理与数字核验（Publication Governance）

Fund methodology: .agents/skills/dalton-conventions/SKILL.md — read before the first deliverable.

在 Dalton 工作流中，**草稿永不被阻止，核验只在正式发布时卡一次**。日常研究笔记放 `research/`，准备正式发布的报告先写在 `drafts/<slug>.md`，经 `check_draft` 自检无误后，调用 `publish_report` 走"数字核验 → 跨家族独立审稿 → PM 审批 → 不可变归档（`published/` + 数据库）"。

## 1. 数字写作与脚注约定（确保 100% 可核验）

正文中一律使用阿拉伯数字（不使用"约五百亿"等汉字数字）。每个关键数字后用 Markdown 脚注标注来源，保证正文干净可读：

```markdown
3Q26 广告收入 512 亿美元，同比 +21%[^e1]；我们的 FY26 EPS 预测 28.40 美元[^m1]，高于一致预期 27.10 美元[^c1]。

[^e1]: evidence:E-20261030-01
[^m1]: model:model/META-model-v13.xlsx#Model!H42
[^c1]: prov:3f6c9a12-0000-0000-0000-000000000001（Yahoo Finance 一致预期，2026-10-28）
```

四种合法脚注目标：
1. `evidence:<E-id>`：指向 `data/thesis.json` 证据台账中的条目（推荐先将核心财报/电话会数字入账）。
2. `model:<path>#<Sheet>!<Cell>`：指向 `data/models.json` 已登记且 `recalculated=true` 的模型单元格。**目标价、IRR、三情景收益必须指向模型单元格**。
3. `prov:<provenance_record_id>`：指向本工作区线程的 provenance 来源记录。**凡是标注为"一致预期 / consensus"的数字，必须指向一致预期接口记录（provider 前缀 `estimates:` 或 `yf_analysis`，或 identity `street_estimate`）**。
4. `f:<id>`：指向 `attachments` 中 `role="facts"` 附件（如 `drafts/<slug>.facts.md`）内 `<!-- FACTS-LEDGER -->` 表格的对应行，核验引擎会继续校验该行的 `ref`。

若报告正文采用 `[引用N]`（如 `（UBS [引用9]）` 或 `[引用3][引用5]`），**末尾必须附引用表**：在报告末尾的 `## 引用` 一节按每行一条列出对应关系（例如 `[引用1]: evidence:E-20261023-01` 或 `[引用3]: model:model/META-model-v01.xlsx!DCF!C12`，模型单元格分隔符 `#` 与 `!` 均支持）。

豁免规则：
- 引用块（`> ...`）中管理层原话里的数字自动豁免；
- 显式带 `〔示意〕`、`[示意]`、`（示意）`、`〔假设〕`、`[假设]`、`（假设）`、`〔估计〕`、`[估计]`、`（估计）`、`〔举例〕`、`[举例]`、`（举例）` 标记的句子自动豁免；写作时须将带 `[假设]` 等标记的句子与包含事实数字的句子**分开写在不同的行**，不在同一行混写假设数字与事实数字。

## 2. 草稿自检：`check_draft(draft_path)` 与两轮语言审查

写完 `drafts/<slug>.md` 后，先调用 `check_draft(draft_path="drafts/<slug>.md")`：
- 生成侧车清单 `drafts/<slug>.audit.md`（按行号列出所有未匹配或冲突数字及原因：`unverified`、`source_conflict`、`period_mismatch`、`unit_mismatch`）；
- 生成带标注副本 `drafts/<slug>.annotated.md`（未核实数字标为 `**27.10 美元**⟨未核实⟩`）；
- **`check_draft` 返回 `ok: true` 只表示审计跑完，不表示通过**：日常交付（研究结论、回答、内部报告）可在明确列出未核实项后交付；**正式发布（`publish_report`）必须先把 `unverified` 清零**；
- 根据 `.audit.md` 补齐脚注或修正数字，直到 `unverified` 降为 0（正式发布的硬门槛；日常交付达不到时按上一条列明）。

正式发布的稿子必须完成两轮语言审查（`check_language`，只标问题；中间产物不审）：
1. **第 1 轮（初稿）**：初稿写完、`check_draft` 通过初检后，调用 `check_language(draft_path="drafts/<slug>.md", round=1)`，读 `drafts/<slug>.md.language.md` 清单并逐条修改草稿（只改语言表达，不动事实、数字、术语、引用编号与判断强度）。
2. **第 2 轮（终稿）**：内容修订（含审稿 `must_fix`〔必改项〕修改）全部完成后、最后一次提交 `publish_report` 之前，调用 `check_language(round=2)` 并按清单完成终稿语言修改；草稿有改动就再调用一次 `check_language(round=2)` 对终稿复核（记录追加在同一 `drafts/<slug>.md.language.json`），然后重跑 `check_draft` 并提交 `publish_report`——审稿与数字核验都绑定终稿哈希，语言修改不能发生在其后。
3. 草稿来自已跑完两轮审查的 workflow（initial-coverage、full-coverage、earnings-deep-update、topic-research、bullbear-doc、dalton-earnings-preview、dalton-call）且未再改动时，`<草稿>.language.json` 已随草稿存在，不必重跑；改过稿就按上一条补第 2 轮复核。
4. 发布稿之外的给人读的 .md 笔记（research/ 检索与对账笔记等）同样各审两轮：第 1 轮审完按清单改，第 2 轮复核，改过就再跑一次 round=2 确认；json/xlsx 等机器文件、bg_data/、data/、lenses_work/、model_dump/、知识层渲染文件与 .audit/.annotated/.language 侧车不审。
5. `check_language` 返回错误（模型不可用、超时）时不写侧车、不算通过：重试或如实汇报未完成，不得跳过发布门禁。

## 3. 正式发布：`publish_report(...)`

仅当草稿定稿且 `check_draft` 通过后调用：
1. **数字核验**：仍有未核实数字时返回 `audit_failed`，按 `.audit.md` 修正后重新调用。
2. **独立审稿（`dalton-reviewer`）**：服务端自动选择与作者不同模型家族的审稿人，按 `dalton-reviewer` 规范逐项覆盖 1–9 项检查并输出审稿结论（`verdict` 三值：`pass`〔通过，进入 PM 审批〕、`revise`〔需修订〕、`block`〔不得发布〕）。结论为 `revise` 时返回 `review_revise`，按 `must_fix`（必改项）修改草稿后再次调用（`nice_to_have`〔可选改进项〕可酌情采纳）；结论为 `block` 时同样停在 `review_revise` 状态，属于事实错误、数字对不上或结论缺乏证据支撑等常规修订解决不了的问题，停止发布、向 PM 说明，等人工处理后再重新提交（不传 `request_id`〔发布请求编号〕）；审稿服务不可用时返回 `review_unavailable`，草稿保留在 `drafts/`，并在 `agenda.json` 登记 `pm_handoffs`。
3. **PM 审批**：
   - 在交互线程中弹出审批卡（`ToolApprovalCard`）；
   - 在自动任务（unattended）运行中不弹 interrupt，状态停在 `awaiting_pm` 并写入 `agenda.pm_handoffs`，待 PM 在交互线程中指示批准时传入 `request_id` 完成发布。
4. **不可变归档**：批准后写入 `published/<YYYY-MM-DD>-<slug>.md`（及 `.xlsx`）、写入 `dalton_publications` 与 `dalton_publication_files`，并在 `updates_thesis=True` 时更新 `thesis.official` 与 `published/INDEX.md`。`published/` 下的文件一旦生成绝不改写。

## 4. 收尾门禁：汇报完成前必须过完成契约（`dalton_check_done`）

- 汇报“发布完成”或“已提交、停在 `awaiting_pm`”之前，必须调用 `dalton_check_done(workflow="dalton-publish", params={"draft_path": "<本稿草稿路径，如 drafts/2026-10-23-call-META.md>", "slug": "<本稿 slug，如 call-META>", "as_of": "<发布日期 YYYY-MM-DD>"})`。`draft_path` 按草稿实际路径传（草稿名通常带日期前缀），`slug` 只用来拼归档路径 `published/<as_of>-<slug>.md`，两者不要混用。
- 契约要求：`draft_path` 指向的草稿及 `check_draft` 生成的侧车（同目录同名，后缀换成 `.annotated.md`、`.audit.md`），且侧车记录的草稿哈希与当前稿一致；`<draft_path>.language.json` 含第 1、2 轮语言审查且最后一条第 2 轮的哈希与当前稿一致；发布状态二选一——`published/<as_of>-<slug>.md` 已归档，或本工作区有该草稿（`draft_path`，相对/`./`/工作区内绝对路径均可）的 `awaiting_pm` 发布请求。
- `done=false` 时按 `missing` 先补齐再查：侧车缺失就对当前稿重跑 `check_draft`；**侧车记录的草稿哈希与当前稿不一致（check_draft 用的是旧草稿）必须对最终稿重跑 `check_draft`**；语言审查缺轮次就按第 2 节补跑 `check_language`（第 2 轮哈希对不上就对终稿再跑一次 round=2 复核）；既无归档也无 `awaiting_pm` 请求就按第 3 节调用 `publish_report` 并处理其返回（`audit_failed` 按工具返回的核验反馈修正后重提，结论为 `revise` 的 `review_revise` 按 `must_fix` 修订后重提；结论为 `block` 时停止发布、草稿留在 `drafts/`，向 PM 说明原因并汇报“未完成”（待人工处理后再重新提交，不传 `request_id`）；`review_unavailable` 时草稿留在 `drafts/`，汇报“未完成”并说明原因）；补不了的缺项只能汇报“未完成”并列出缺项与原因，不得汇报“完成”。
