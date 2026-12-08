# sync17 第 6 步：提示词渲染对照报告

## 渲染方法与基准

- **对照基准**：主分支 `49fe4fd60`（sync17 合并提交 `0e828c4ef` 的第一父，对应 `origin/dalton/main`）vs 当前分支 `HEAD`（含第 6 步 Drive 默认关闭修正）。
- **渲染方式**：通过 `git archive 49fe4fd60 | tar -x -C /tmp/sync17-main-prompts` 导出主分支完整代码树到临时目录，分别在主分支与本分支使用同一 Python 环境运行 `scripts/utils/render_prompt.py --role <role> --research-writing --no-color -o <out>`，覆盖全部 4 组组合：
  1. `analyst` × `everflow`（`APP_ENV=dalton DALTON_PROFILE=everflow`）
  2. `chief_of_staff` × `everflow`（`APP_ENV=dalton DALTON_PROFILE=everflow`）
  3. `analyst` × `core`（`APP_ENV=core DALTON_PROFILE=core`）
  4. `chief_of_staff` × `core`（`APP_ENV=core DALTON_PROFILE=core`）
- **补充渲染覆盖**（因 `render_prompt.py` 默认 `STUB_USER_PROFILE` 未填满所有字段）：
  - 以完整 `user_profile`（含 `investment_profile`、`agent_preference`、`trading_permission`、`user_data_counts`）分别渲染 `main_agent_steering=True` 与 `is_cross_user=True` 的 `components/user_profile.md.j2`；
  - 渲染 `lean` 模式与 `detailed` 模式的 `system.md.j2`、共享工作区模式 `components/memory.md.j2`（`user_memory_enabled=False`）、`envelope/baseline_identity.md.j2`，以及全部 5 个内置子代理（`research`、`general-purpose`、`report-builder`、`data-prep`、`equity-analyst`）。
  - 核对全量 `DALTON-HOOK(...)` 标注：主分支 `src/ptc_agent/agent/prompts/` 共 113 处，本分支 `src/harness/agent/prompts/` + `src/packs/finance/prompts/` 共 112 处（减少的 1 处为 `prompts.yaml` 中上游将 `prompt_version` / `rebuild_before` 从 3 升至 4 后移除的 `prompt-audit-text` 旧版本注释）。

## 渲染总览（字符数与逐字比对）

| 形态 | 角色 | 主分支字符数 | 本分支字符数 | 差值 | 结论 |
|---|---|---:|---:|---:|---|
| `everflow` | `analyst` | 43,503 | 42,018 | -1,485 | 仅上游备忘录退役 2 处变更 |
| `everflow` | `chief_of_staff` | 49,535 | 48,050 | -1,485 | 仅上游备忘录退役 2 处变更 |
| `core` | `analyst` | 41,278 | 39,793 | -1,485 | 仅上游备忘录退役 2 处变更 |
| `core` | `chief_of_staff` | 47,170 | 45,685 | -1,485 | 仅上游备忘录退役 2 处变更 |
| `everflow` / `core` | `user_profile`（完整画像 × 常规/跨人 × 两角色） | 逐字一致 | 逐字一致 | 0 | 模板拆分后输出完全一致 |
| `everflow` / `core` | `baseline_identity` / `memory`（共享模式） | 逐字一致 | 逐字一致 | 0 | 模板拆分后输出完全一致 |
| `everflow` / `core` | 5 个内置子代理 | 仅 `workspace_paths` 1 行 | 仅 `workspace_paths` 1 行 | -25 / 0 | 仅 `.agents/user/` 去 `and memos` |

> 另注：此前第 4c 步重录的 `tests/unit/dalton/snapshots/everflow/app_env_empty/` 快照因上游把 Drive 改为 `gate=NONE` 而意外渗入 `<drive_system>`（11 行）与 `langalpha-doc` 中的 Drive 条目（1 行）；在本步用 `DALTON-HOOK(drive-kill-switch)` 把 Dalton 默认关闭 Drive 补齐后，已重新生成 `app_env_empty/` 快照，`<drive_system>` 与 Drive 文档条目已全部消除。

---

## 逐段差异清单

### 1. `system.md.j2` 与 `workspace_paths.md.j2`（主系统提示词骨架）

- **上游有意改动**：
  - `components/workspace_paths.md.j2:35`：`.agents/user/` 行由 `User profile, memory and memos; follows the user everywhere (memos read only)` 改为 `User profile and memory; follows the user everywhere`（上游 PR #935 退役独立备忘录存储；已定决定随上游退役）。
  - `system.md.j2`：移除 `memo_enabled` 条件块及 `<memo_system>`（含 `components/memo.md.j2` 删除，计 -1,460 字符）；`prompts.yaml` 移除 `memo_enabled` 默认值，并将 `prompt_version` / `rebuild_before` 从 3 升至 4。
  - `envelope/update_row.md.j2:154`：`file_mount` 降级提示中 `(memory, memos, profile, automations, workflows)` 改为 `(memory, profile, automations, workflows)`。
  - `components/drive.md.j2`（Drive 开启时才渲染，当前 Everflow/Core 均默认关闭）：移除 `memo_in_drive` 旧备忘录引用段，新增在 `agent.md` 的 Reusable 下登记备忘录路径的指引。
- **Dalton 内容丢失**：无。首行 `DALTON-HOOK(brand-name)` / `DALTON-HOOK(standalone-core)`、`DALTON-HOOK(html-md-canonical)`（`dalton_deliverable.md.j2`）、`DALTON-HOOK(research-writing)`（`research_writing.md.j2`）均完整保留且逐字一致。
- **Dalton 内容位置变了**：无（模板目录随上游重构由 `src/ptc_agent/agent/prompts/` 迁移至 `src/harness/agent/prompts/`，渲染位置不变）。

### 2. `user_profile.md.j2` + `src/packs/finance/prompts/slots/user_profile.sections/finance.md.j2`

- **上游有意改动**：
  - 上游将金融专属段（`## Investment Profile`、`## Financial Context`、`## Trading Permission`）从 `src/harness/agent/prompts/templates/components/user_profile.md.j2` 拆入 `src/packs/finance/prompts/slots/user_profile.sections/finance.md.j2`，主模板通过 `{% for t in slots('user_profile.sections') %}{% include t %}{% endfor %}` 注入；`components/trading_permission.md.j2` 移至 `src/packs/finance/prompts/components/trading_permission.md.j2`。
  - `components/agent_preferences.md.j2` 将金融领域词（`asked_work`、`question`、`updates`、`alert`）参数化为 `preference_terms`，由 `src/packs/finance/agent.py` 提供原值。
- **Dalton 内容丢失**：无。完整画像（含 `investment_profile`、`agent_preference`、`trading_permission`、`user_data_counts`）在 `everflow` 与 `core`、`analyst` 与 `chief_of_staff`、常规与跨人（`is_cross_user=True`）全部 8 组组合下渲染输出均与主分支逐字一致。
- **Dalton 内容位置变了**：
  - `DALTON-HOOK(prompt-audit-text)`（隐藏 Trading 设置页指引）随 `trading_permission.md.j2` 迁至 `src/packs/finance/prompts/components/trading_permission.md.j2`。
  - `DALTON-HOOK(colleague-access)`（跨人只读说明）、`DALTON-HOOK(html-md-canonical)`、`DALTON-HOOK(prompt-audit-text)` / `DALTON-HOOK(standalone-core)` / `DALTON-HOOK(cos-settings-tools)`（`## Automations` 中文受管任务段落）仍在 `src/harness/agent/prompts/templates/components/user_profile.md.j2`，渲染顺序与主分支一致。

### 3. `memory.md.j2` + `src/packs/finance/prompts/slots/memory.*/finance.md.j2`

- **上游有意改动**：
  - 上游将金融领域词（`who`、`user_tier`、`workspace_tier`、`user_type`、`project_type`、`person`、`project_moment`、`stale_facts`）参数化为 `memory_terms`（由 `src/packs/finance/agent.py` 注入原值）。
  - 将 `user_investor_profile.md`、`project_working_agreements.md` / `project_watchlist.md`、`### The investor mandate` 及 `What NOT to save` 拆为 5 个 slot：`memory.user_examples`、`memory.workspace_examples`、`memory.user_mandate`、`memory.not_saved_first`、`memory.not_saved_last`。
- **Dalton 内容丢失**：无。`everflow` / `core` 下普通模式与共享工作区模式（`user_memory_enabled=False`）渲染结果与主分支逐字一致。
- **Dalton 内容位置变了**：
  - `DALTON-HOOK(prompt-compaction)` 的工作区记忆示例（去掉 `project_thesis_...`、仅保留 `project_working_agreements.md` 与 `project_watchlist.md`）移至 `src/packs/finance/prompts/slots/memory.workspace_examples/finance.md.j2`。
  - `## What NOT to save` 中的 `DALTON-HOOK(prompt-compaction)` 压缩单段保留在 `components/memory.md.j2`，并通过 `{% if false %}` 保留 `memory.not_saved_first` / `memory.not_saved_last` 两个 slot 声明以通过 pack 契约校验。

### 4. `tool_guide.md.j2` + `src/packs/finance/prompts/slots/tool_guide.*/finance.md.j2`

- **上游有意改动**：
  - 上游将 `Financial (Direct)` 三处金融块拆至 3 个 slot：`tool_guide.tiers`、`tool_guide.routing`、`tool_guide.direct_tools`（均在 `src/packs/finance/prompts/slots/`），并把 `finance_enabled` / `market_watch_enabled` 默认值迁入 `src/packs/finance/agent.py`。
- **Dalton 内容丢失**：无。`DALTON-HOOK(tool-guide-research)`、`DALTON-HOOK(data-map)`、`DALTON-HOOK(market-regime)` 及 `<data_map>` 注入在 Everflow / Core 下均与主分支逐字一致。
- **Dalton 内容位置变了**：
  - `## Financial Tools (Direct)` 下的 `DALTON-HOOK(prompt-compaction)`（精简表格 + 「报告工具实际返回的价格时间和交易时段。」）随该段迁至 `src/packs/finance/prompts/slots/tool_guide.direct_tools/finance.md.j2`，渲染位置与文本完全不变。

### 5. `chief_of_staff.md.j2` + `src/packs/finance/prompts/slots/chief_of_staff.examples/finance.md.j2`

- **上游有意改动**：
  - 上游将示例工作区名（`NVDA`）等词汇参数化为 `chief_of_staff_terms`（由 `src/packs/finance/agent.py` 注入原值），并将上游示例表拆入 `src/packs/finance/prompts/slots/chief_of_staff.examples/finance.md.j2`。
- **Dalton 内容丢失**：无。全部 Dalton 研究总监钩子（`prompt-compaction`、`workspace-sharing-settings`、`cos-research-depth`、`data-map`、`team-memory-toggle`、`prompt-audit-text`、`skills-registry`、`dispatch-delivery`、`colleague-access`、`cos-verbatim-forward`、`workspace-dedup`、`cos-settings-tools`、`watchlist`）均完整保留，渲染输出除上述 `<memo_system>` 与 `.agents/user/` 退役外与主分支逐字一致。
- **Dalton 内容位置变了**：
  - 模板末尾 `DALTON-HOOK(prompt-compaction)`（删除场景示例表）仍保留在 `components/chief_of_staff.md.j2`，新增 `{% if false %}` 包装 `slots('chief_of_staff.examples')` 以满足 pack 槽位校验。

### 6. 其他拆分模板（`visualizations.md.j2`、`baseline_identity.md.j2`）

- **上游有意改动**：`visualizations.md.j2` 的 `chart_annotation_enabled` 段落迁入 `src/packs/finance/prompts/slots/visualizations.surfaces/finance.md.j2`；`baseline_identity.md.j2` 的 `Preferred market` 行迁入 `src/packs/finance/prompts/slots/baseline_identity.fields/finance.md.j2`。
- **Dalton 内容丢失 / 位置变化**：无丢失，渲染输出逐字一致。

## 结论

4 组主提示词（`analyst` / `chief_of_staff` × `everflow` / `core`）及完整画像、共享记忆、`lean` 模式、5 个内置子代理的对照均已完成：**无任何 Dalton 提示词内容丢失，无需补回模板段落**；唯一渲染差异为上游 PR #935 退役独立备忘录存储（已定决定随上游退役），其余模板拆分为 finance pack slot 均在默认加载 `finance` pack 时输出逐字一致。
