# 财报日历按人同步设计文档（定稿）

> **状态**：设计定稿（2026-12-17，落实全部 lead 裁定）  
> **适用形态**：同一套代码同时服务 Everflow 生产（`DALTON_PROFILE=everflow`）与独立核心安装（`DALTON_PROFILE=core`）；能力门控统一走 `src.dalton.capabilities`（`personal_integration_capability(provider, "calendar")`）。  
> **关联文档**：[google-workspace-official.md](../features/google-workspace-official.md)、[OPERATIONS.md](../OPERATIONS.md) §8、[EARNINGS_CALENDAR_CUTOVER_RUNBOOK.md](../../../scripts/dalton/ops/prod/EARNINGS_CALENDAR_CUTOVER_RUNBOOK.md)

---

## 0. 结论概要

财报日历同步以通用技能插件 `dalton-earnings-calendar-sync` 提供，全体在职成员（`admin` / `internal` / `external`）均可在本人交互对话中按需创建定时同步任务，将指定代码或个人覆盖列表的官方财报日期写入本人拥有的 Google 日历（官方接口）或飞书日历（Calendar v4）。

| 维度 | 定稿方案 |
|---|---|
| **适用人群与计费** | `admin`、`internal`、`external` 全部在职成员可用；消费记入 `automation.user_id` 本人，受 `daily_cap_usd`、`notional_daily_cap_usd`、`unattended_cash_daily_cap_usd` 约束。 |
| **服务端固定组装** | 每人一条财报日历任务，携带日历参数调用 `dalton_schedule_automation` 时，五项字段由服务端固定：`name="dalton-my-earnings-calendar"`、指令固定调用 `dalton-earnings-calendar-sync`、直接写入 `scope="personal"`（跳过分类器推断）、`workspace_id` 固定为本人 Home（`resolve_caller_home_workspace_id(caller)`）以及 `metadata.earnings_calendar`；模型仅决定公司名单、目标日历与 cron 运行时间。改绑（含跨 Google / 飞书）按「本人带 `earnings_calendar` 绑定的那一条任务」定位并在同一 `automation_id` 上更新。 |
| **唯一守卫与五项锁定** | 仅允许在本人交互轮次经 `dalton_schedule_automation` 的 3 个受限参数写入或改绑；`src/dalton` 提供单一守卫函数覆盖 Dalton 调度、REST 创建/PATCH、自动化文件更新与修改历史回退（`automation_recycle.py`），锁死名字、指令、`scope`、`workspace_id`、绑定五项（一致保留、变更拒绝；回退时保持五项当前值、仅回退其余字段）。 |
| **双日历所有权** | Google（REST `calendarList.list` `accessRole == "owner"`）与飞书（Calendar v4 `GET /open-apis/calendar/v4/calendars` `role == "owner"`）二选一；选单与每次写前双端核验本人为 `owner`。 |
| **单一受控动作** | 复用已有 `dalton_calendar`，仅向自动任务开放单一动作 `earnings_sync`（省略 `plan` 做连通与授权检查），执行校验复用 `lock_report_execution` 返回列与 `check_execution_identity`（严格 `status == "running"`）。 |
| **事件与账本隔离** | 受管正文携带 `automation_id`，新增/去重/改期/删除均锁本任务；`plan` 携带生成时绑定供写前比对；账本按 `state/earnings-calendar-sync/<automation_id>/` 隔离，首轮在本人 Home 自动初始化。 |
| **切流与去人名** | 前 3 步增量合入，Richard 现有任务持续运行；第 4 步一次完成停旧、原地补标、迁账本、持久化更新（含 `scope="personal"`）、清理单属主代码及全部调用方；`gws` 本体按 2027-01-31 退役。 |

---

## 1. 现状核实与单属主位置清单

### 1.1 现有链路与基础能力

1. **参考实现**：`plugins/dalton/skills/dalton-richard-earnings/SKILL.md:1-10` 与 `scripts/richard_earnings.py:1-1558` 每周六运行，状态位于 `state/richard-earnings/`，旧写入经 `dalton_office.gcal` → 研究宿主 `scripts/dalton/research_runtime/host_connectors/office.py:962-1061` → `src/dalton/app/tracker_calendar_router.py:134-246` → `src/dalton/integrations/tracker_calendar.py:240-1032`。
2. **个人双日历与底座**：
   - Google 官方客户端在 `src/dalton/integrations/google_calendar.py`（每周同步与日历列表用 Calendar REST v3；对话里手动改日历用官方 MCP 加确认卡）；
   - 飞书日历客户端在 `src/dalton/integrations/feishu_calendar.py`（`:504-537` 列日历返回 `role`，`:539-780` 事件读写，`:1041-1143` 统一写执行器 `execute_feishu_calendar_write`）；
   - `dalton_calendar`（`src/dalton/tools/calendar_tools.py`、`src/dalton/tools/__init__.py:170-183`）已注册 `min_tier="any"` + `any_capabilities=(GOOGLE_CALENDAR, FEISHU_CALENDAR)`；
   - `is_calendar_write_authorized`（`src/dalton/services/user_integrations_oauth.py:797-896`）已统一覆盖 Google 与飞书个人日历写授权；
   - 外部成员已可用 `/api/v1/dalton/watchlist/*`（`src/dalton/app/watchlist.py:1-100`）、`dalton_schedule_automation`（`src/dalton/tools/__init__.py:224-229, 364-369`），费用经 `carried_recorded_as(automation)`（`src/server/services/shared_workspaces/turn.py:36-43`）记入本人，受 `src/dalton/budget/gate.py:95-165` 与 `src/dalton/autonomy/preflight.py:414-450` 约束。
3. **与 `dalton-earnings-calendar` 的关系**：`plugins/dalton/skills/dalton-earnings-calendar/SKILL.md` 由 `src/dalton/coverage/service.py:1158-1239` 维护，专责扫描共享 `coverage.yaml`、维护内部台账与 `tm3/t0/tp1` 研报排期，保持原样；`dalton-earnings-calendar-sync` 专责个人外部日历同步，两者独立运行。

### 1.2 单属主假设与清理清单

| 类别 | 位置（`文件:行号`） | 改造动作 |
|---|---|---|
| 单属主环境变量 | `src/dalton/settings.py:1139-1159` | 第 4 步删除 `DALTON_TRACKER_CALENDAR_OWNER_ID` 与 `DALTON_TRACKER_CALENDAR_AUTOMATION_ID`。 |
| OAuth 写权限 | `src/dalton/services/user_integrations_oauth.py:122, 713-765, 849, 1119-1124, 2587, 4769` | 第 2 步开放全体成员走 `is_calendar_write_authorized`；第 4 步删除 `is_tracker_calendar_owner` 与 `is_tracker_calendar_write_authorized`。 |
| 集成路由 | `src/dalton/app/integrations_router.py:107-108, 380, 480, 499-503, 720-732` | 第 2 步开放全体成员个人日历写权限与 owner 过滤；第 4 步随删除函数同步清理全部导入与单属主分支。 |
| 兄弟行刷新与断开清理 | `src/dalton/services/user_integrations_lifecycle.py:330-337, 689, 1011, 1525`、`src/dalton/services/integration_data_purge.py:2499-2508` | 第 2 步兄弟行仅按 `granted_scopes` 收敛；断开按 `(user_id, provider)` 记录 `_tracker_context` 并保留 `tracker_calendar_id` 键（同步兼容既有手册与 `user_integrations.py:238`）。 |
| 财报执行与路由 | `src/dalton/integrations/tracker_calendar.py:240-1032`、`src/dalton/app/tracker_calendar_router.py:32, 55, 166-225` | 协议下沉至 `google_calendar.py` 与 `feishu_calendar.py`；第 4 步删除单属主旧路径、`authorize_tracker_calendar_execution` 与 `DALTON_GCAL_CALENDAR_ID` 兜底。 |
| 研究宿主转发 | `scripts/dalton/research_runtime/host_connectors/office.py:401-415, 962-1061` | 按人同步直连 `dalton_calendar`；第 4 步删除已无调用方的 `official_mcp` 转发，`legacy_gws` 保留至 2027-01-31。 |
| 名单准备 | `src/dalton/watchlist/task_owner.py:110-128, 201-207, 575-760` | 仅在此文件支持个人财报任务（含 `external`），按 `automation.user_id` 查覆盖或按 `tickers` 渲染隔离文件；市场复用 `infer_market` / `infer_ticker_market`；`_is_company_home_workspace` 保持原样。 |
| 前端与错误码 | `web/src/pages/Settings/panels/dalton/PersonalIntegrationsCard.tsx`、`personalIntegrationsApi.ts`、`feishu_mail_proxy_codes.py:96` | 第 3 步清理单属主专属控件与旧错误码，Google 与飞书统一使用卡片已有个人日历写权限入口。 |
| 技能、探针与手册 | `plugins/dalton/skills/dalton-richard-earnings/`、`scripts/dalton/ops/gws_migration_probe.py:915-1049, 2840-2854, 2950-2985`、Runbook 与文档 | 抽象为 `dalton-earnings-calendar-sync`；第 4 步探针改 `--user-id` + `--provider` 直调后端检查、`drain` 按声明式技能查全量任务，并删除旧技能目录。 |

---

## 2. 服务端固定组装、绑定唯一入口与核心安装门控

### 2.1 服务端整体组装与固定契约

1. **受限参数**：在已有 `dalton_schedule_automation`（`src/dalton/tools/director_tools.py:1647`）新增 **3 个可选参数**：
   - `calendar_provider: Literal["google", "feishu"] | None = None`
   - `calendar_id: str | None = None`
   - `tickers: list[str] | str | None = None`
   - 三个参数在更新既有财报任务时省略即保持库存原值（如仅改名单则保留原日历绑定，仅换日历则保留原名单）。
2. **服务端固定五项与单任务定位**：在 `schedule_dalton_automation_helper`（`src/dalton/autonomy/schedule.py:1189, 1347-1359`）单点放行本人交互轮次携带上述日历参数（或更新本人已有带 `metadata.earnings_calendar` 任务）的调用（研究总监与分析师均适用）。**每人维护一条财报日历任务**：新建与改绑（含跨 Google / 飞书切换）均按「本人名下带 `metadata.earnings_calendar` 绑定的那一条任务」定位（脱离名字拼渠道），在同一 `automation_id` 上更新目标。以下五项字段全部由服务端固定，模型仅决定公司名单、目标日历与 cron 运行时间：
   - **任务名**：固定为 `dalton-my-earnings-calendar`（符合现有 `dalton-<slug>` 命名校验）；
   - **指令**：固定为调用 `writes_tracker_calendar: true` 声明技能 `dalton-earnings-calendar-sync` 的标准执行指令（关闭任意提示词注入口子）；
   - **工作区**：固定解析为 `resolve_caller_home_workspace_id(caller)`（调用者本人 Home 的真实 UUID），个人覆盖名单输入文件随之写入本人 Home 的 `state/watchlist_input/<run_id>.yaml`，`_is_company_home_workspace` 保持原样；
   - **`scope`**：服务端组装路径直接写入 `scope="personal"`（跳过分类器推断），之后任何写入均保留该 `scope`；
   - **`metadata.earnings_calendar`**：服务端组装为：
     ```json
     {
       "earnings_calendar": {
         "provider": "google | feishu",
         "calendar_id": "<本人拥有（owner）的子日历 ID>",
         "tickers": ["AAPL", "MSFT", "0700.HK"]
       }
     }
     ```
     名单属主取 `automation.user_id`；`tickers` 经已有 `normalize_tickers_input`（`src/dalton/watchlist/service.py:93`）规范化，空列表 `[]` 表示动态读本人 `dalton_coverage`，非空列表表示明确代码列表；运行时间沿用现有 cron 字段与部署时区（`DALTON_TIMEZONE`），默认周六 07:00，用户指定其他 cron 计划直接沿用现有调度校验。
3. **私密会话约束**：个人日历选单延续现有私密会话守卫（`src/dalton/services/personal_integration_guard.py:846`）；在共享工作区发起配置时，智能体提示切回本人 Home / 私密对话继续。

### 2.2 绑定唯一写入口与五项固定字段守卫

在 `src/dalton/` 提供**一个共用守卫函数**（例如 `guard_earnings_calendar_binding_write`），所有写自动化的入口统一调用，保护名字（`name`）、指令（`instruction`）、`scope`、`workspace_id` 与绑定（`metadata.earnings_calendar`）五项服务端固定字段：
- **Dalton 调度入口**：`PUT /api/v1/dalton/automations/{name}`（`src/dalton/app/router.py:2149` → `src/dalton/autonomy/schedule.py`），拒绝外部 `entry`/`spec`/`metadata` 篡改这五项；
- **通用 REST 创建 / PATCH 与自动化文件更新**：两条路径均汇聚至 `src/server/services/automations/lifecycle.py`（`create_automation` `:698`、`update_automation` `:1423`；`src/server/app/automations.py` 与 `src/server/services/automations/file.py:1170, 1216` 均调用此处），在该上游文件内仅留 **1 行 `DALTON-HOOK(earnings-calendar-binding)`** 调用该守卫函数；
- **修改历史回退**：`src/dalton/services/automation_recycle.py:1074`（`rollback_automation`）调用同一守卫函数。

**统一守卫规则**：
1. 普通写入口（调度、REST 创建/PATCH、自动化文件更新）：请求中五项（名字、指令、`scope`、`workspace_id`、`metadata.earnings_calendar`）与库存相同 → **保留**（保障网页「自动化」页整包 PATCH 报告投递、cron 等其余字段时顺利保存并完整保留五项与 `scope="personal"`）；任一项不同或外部新加 `earnings_calendar` → **拒绝**；
2. 修改历史回退（`automation_recycle.py`）：对带 `metadata.earnings_calendar` 的任务执行回退时，保持上述五项当前值原样留存，仅回退其余字段（如 cron、报告投递配置等）。

新建与改绑仅在**本人交互轮次**经 `dalton_schedule_automation` 三个受限参数放行，后台自动任务运行中一律拒绝；写入前服务端依次核验：① `personal_integration_capability(provider, "calendar")` 已启用；② 本人连接有效且 `is_calendar_write_authorized(conn)` 成立；③ 对应渠道适配器核对目标 `calendar_id` 归本人所有（`owner`）。首版对话负责建任务、改名单与改绑，网页「自动化」页与 `la automations` 继续管理通用启停与删除。

### 2.3 核心安装（`DALTON_PROFILE=core`）能力门控

统一调用 `personal_integration_capability(provider, "calendar")`（`src/dalton/capabilities.py:551`）检查 `CapabilityId.GOOGLE_CALENDAR` 与 `CapabilityId.FEISHU_CALENDAR`：
- **两项日历能力均关闭**：技能因 `visible_with_capabilities: [google_calendar, feishu_calendar]` 隐藏，且 `schedule_dalton_automation_helper`、`dalton_calendar(action="earnings_sync")` 与 `tracker_calendar` 入口直接拒绝；
- **仅开 Google 或仅开飞书**：仅放行已启用的一路，另一路在参数校验与执行入口均直接拒绝；
- **零研究宿主依赖**：建任务、名单渲染与 `earnings_sync` 全程在主后端与用户沙箱内完成，核心安装无 `:8951` 研究宿主照常运行。

---

## 3. 双日历统一写入、所有权校验与事件/账本隔离

### 3.1 分层职责（渠道协议下沉至渠道模块）

```mermaid
flowchart TD
    A["自动任务: dalton_calendar(action='earnings_sync', plan=None | {...})"] --> B["通用层: src/dalton/integrations/tracker_calendar.py\n执行校验 + 受管标记 + 计划绑定比对 + 能力分派"]
    B -- provider == google --> C["Google 模块: src/dalton/integrations/google_calendar.py\nCalendar REST v3 owner 列表/复核与每周同步事件读写"]
    B -- provider == feishu --> D["飞书模块: src/dalton/integrations/feishu_calendar.py\nCalendar v4 owner 列表/复核 + list/create/delete (复用 execute_feishu_calendar_write)"]
```

- **`src/dalton/integrations/tracker_calendar.py`**：仅负责通用执行授权、按任务受管标记生成与判定、`plan` 绑定一致性比对、`personal_integration_capability(provider, "calendar")` 能力检查与适配器分派。
- **`src/dalton/integrations/google_calendar.py`**：承载 Google 候选日历列表（Calendar REST v3 `calendarList.list`）、`owner` 复核及事件读写：每周同步用 Calendar REST v3（`events.list` / `events.get` / `events.insert` / `events.delete` / `events.patch`，`sendUpdates=none`）；对话里手动改日历用官方 MCP 加确认卡。
- **`src/dalton/integrations/feishu_calendar.py`**：承载飞书候选日历列表（Calendar v4 `GET /open-apis/calendar/v4/calendars`）、`owner` 复核、Calendar v4 的 `list_events_page` / `get_event` / `execute_feishu_calendar_write(create_event | delete_event, requires_second_confirm=False)`（`need_notification=False`）。

### 3.2 只写本人拥有的日历（含角色取值出处）

- **所有权判定口径**：
  - **Google 日历**：按 Google Calendar REST API `calendarList.list` 文档定义的 `accessRole` 字段判断，要求 `accessRole == "owner"`（其他取值 `writer` / `reader` / `freeBusyReader` 均排除，对应 `src/dalton/integrations/google_calendar.py:510`）；
  - **飞书日历**：按飞书开放平台 Calendar v4「查询日历列表（`GET /open-apis/calendar/v4/calendars`）」文档定义的 `calendar_list[].role` 字段判断，要求 `role == "owner"`（接口枚举为 `owner` / `writer` / `reader` / `free_busy_reader` / `unknown`，对应 `src/dalton/integrations/feishu_calendar.py:521-535`）。
- **双端核验**：财报选单（`dalton_calendar(action="list_calendars", owner_only=True)`）仅展示本人 `owner` 日历，普通个人日历查询维持原用途；建任务、改绑及每次 `earnings_sync` 写入前由各渠道适配器再复核一次 `owner` 归属。

### 3.3 单一受控动作 `earnings_sync` 与执行校验

- `dalton_calendar`（`src/dalton/tools/calendar_tools.py`）对自动任务**仅放行 `action="earnings_sync"`**；所有常规个人动作（含 `list_calendars`、`check_availability`、`list_events`、`create_event`、`update_event`、`delete_event`）维持原有自动任务拒绝路径。
- **双模式**：`plan=None` 执行只读连通、能力、写权限与 `owner` 检查（运维探针直接调用后端检查函数）；传入 `plan={...}` 时执行同步写入。
- **执行身份校验（零复用单属主旧函数）**：新入口仅复用 `lock_report_execution`（`src/dalton/database/automation_reports.py:2148`，保持 SQL 与返回列原样）与 `check_execution_identity`（`automation_reports.py:1782`，传入 `continues_run_id=None` 严格要求 `status == "running"`），独立于旧单属主函数 `authorize_tracker_calendar_execution`；同时核验：① `scope == "personal"` 且 `automation.user_id == caller_user_id`；② 任务带服务端 `metadata.earnings_calendar` 且所属技能声明 `writes_tracker_calendar: true`；③ 连接为 `connected`、`is_calendar_write_authorized(conn)` 成立且 `auth_epoch`、`provider_account_id` 一致。
- **连接断开处理**：主动断开在 `user_integrations_lifecycle.py` / `integration_data_purge.py` 按 `(user_id, provider)` 记录 `_tracker_context`（保留 `tracker_calendar_id` 键并附带 `provider`）并置 `tracker_reconcile_needed = TRUE`；运行时直接复用连接状态（`disconnected` / `needs_reauth`）拒绝写入并提示重连。

### 3.4 事件归属、计划绑定一致性与账本按任务隔离

1. **受管标记与后端生成字段**：受管正文统一追加 `Created by Dalton earnings tracker | automation_id=<automation_id>`；标题（`^.+ \([A-Z0-9.]+\) Earnings — `）、起止时间、时区、受管正文、零参会人、静默通知全由后端生成，拒绝参会人或通知等普通日历参数。新增、去重、改期与删前读回全部仅匹配携带本任务 `automation_id` 的事件，运行时零旧标记兼容分支。
2. **计划与写入绑定一致**：脚本 `plan` 子命令生成的计划体携带生成时的绑定 `{provider, calendar_id}`；后端 `earnings_sync` 写入前将其与任务库存当前 `metadata.earnings_calendar` 比对，两者不一致即拒绝本轮写入（下周按新绑定重跑），避免运行途中改绑把旧计划写进新日历。
3. **账本按任务隔离与首轮初始化**：
   - 每个任务独享本人 Home 下的 `state/earnings-calendar-sync/<automation_id>/watchlist.json` 与 `state/earnings-calendar-sync/<automation_id>/scans/<日期>/`，账本头部记录 `binding: {automation_id, provider, calendar_id, provider_account_id}`；
   - **首轮运行初始化**：任务首轮在本人 Home 运行时检测到账本尚不存在即自动初始化空账本并写入当前绑定头（Richard 迁移先拷贝原账本再恢复任务，直接沿用原账本）；
   - **改绑新目标（含跨 Google / 飞书）**：按本人带 `metadata.earnings_calendar` 的那一条任务定位并在同一 `automation_id` 上更新绑定；下轮运行时检测到当前 `(provider, calendar_id)` 与账本 `binding` 不同，按新目标初始化空账本开始写入，旧目标子日历历史日程保留并告知用户，旧目标待删队列隔离于新目标之外；
   - **部分成功重试**：后端每次 `create_event` 前在目标日期窗口内按 `(ticker, automation_id)` 查远端已存在受管事件，命中则复用原事件 ID 回填账本，避免重复创建。

---

## 4. 技能说明（渐进披露）与名单准备

### 4.1 两种名单统一渲染（仅改 `src/dalton/watchlist/task_owner.py`）

`src/server/services/automation_executor.py:1536-1572` 调用点保持原样，仅扩展 `src/dalton/watchlist/task_owner.py`：
- 识别带 `metadata.earnings_calendar` 的个人任务（含 `external` 成员）并校验账户在职状态；
- `tickers` 为空：实时查 `dalton_coverage` 中 `automation.user_id` 最新覆盖行渲染 `state/watchlist_input/<run_id>.yaml`；
- `tickers` 非空：经 `normalize_tickers_input` 规范化，市场归属直接调用仓库已有 `infer_market`（`src/dalton/coverage/models.py:87`） / `infer_ticker_market`（`src/dalton/coverage/identity.py:110`），渲染同格式输入文件；
- 个人周扫默认将纯文本汇总直接作为当轮最终回复输出，仅当任务同时配置 `report_profile` 且会话挂载 `automation_report` 时再提交报告。

### 4.2 通用技能结构（`plugins/dalton/skills/dalton-earnings-calendar-sync/`）

- **`SKILL.md`（精简正文，两形态共享定稿）**：
  ```yaml
  ---
  name: dalton-earnings-calendar-sync
  description: "按个人指定代码或覆盖列表，每周核查官方财报披露日并同步至本人拥有的 Google 或飞书日历；支持对话按需创建、修改与停用。"
  report_profiles: [earnings-calendar-sync]
  report_profile_labels: {earnings-calendar-sync: {zh-CN: "个人财报日历同步", en-US: "Personal Earnings Calendar Sync"}}
  reads_owner_watchlist: true
  writes_tracker_calendar: true
  depends_on_skills: [dalton-conventions]
  visible_with_capabilities: [google_calendar, feishu_calendar]
  ---
  ```
  - **对话配置（建 / 改 / 停）**：① 调 `dalton_calendar(action="list_calendars", owner_only=True)` 查本人拥有的日历与写权限（未连或未授权则指引去个人设置页授权）；② 仅追问用户尚未明确的选择（目标日历、代码列表或覆盖列表）；③ 调 `dalton_schedule_automation(action="upsert"|"pause"|"resume", calendar_provider=..., calendar_id=..., tickers=...)`，由服务端在本人 Home 固定组装并保存。
  - **定时周扫**：① 调 `dalton_calendar(action="earnings_sync")`（无 `plan`）完成连通与授权检查并运行脚本 `self-test --coverage-file <路径>`；② 运行 `roll`（首轮自动初始化空账本）、`list`，核查官方披露日并 `record`（市场判定细则按需读 `references/source-rules.md`）；③ 运行 `plan`（附带当前绑定）→ 调 1 次 `dalton_calendar(action="earnings_sync", plan=...)` → 运行 `commit` 落盘 → 运行 `summary` 输出汇总。
- **引用页（按需读取）**：`references/setup-and-troubleshoot.md`（私密会话指引、双日历二选一、飞书 99991672/99991679 提示、改绑说明与重连步骤）与 `references/source-rules.md`（美/港/A 股官方来源判定口径与财季标签细则）。
- **脚本**：`scripts/earnings_calendar_sync.py`（纯本地 `self-test`/`roll`/`list`/`record`/`plan`/`commit`/`summary`，零外网凭据）。

---

## 5. 分离原则与插件化原则自查

1. **参考实现抽象与去人名（清单第 18 条）**：技能目录、脚本、`report_profile` 与账本路径统一改为 `dalton-earnings-calendar-sync` / `earnings_calendar_sync.py` / `earnings-calendar-sync` / `state/earnings-calendar-sync/<automation_id>/`，删除个人样本 `references/watchlist_universe.json`，第 4 步切换时对 Richard 旧事件原地补标后运行时零旧标记兼容分支，同步删除旧目录。
2. **复用已有规则与通用概念（清单第 16、21 条）**：市场判断复用 `infer_market` / `infer_ticker_market`，代码规范化复用 `normalize_tickers_input`，能力映射复用 `personal_integration_capability(provider, "calendar")`，写权限复用 `is_calendar_write_authorized`，执行校验复用 `lock_report_execution` + `check_execution_identity`；核心只认 `user_id`、`automation_id`、`provider`、`calendar_id`、`tickers` 与 `writes_tracker_calendar: true`，零人名、零公司名、零群 ID。
3. **声明式插件与能力唯一真源（清单第 20、22 条）**：形态只用 `src.dalton.profile`，能力只用 `src.dalton.capabilities`，前端只用 `useCapabilities()`；技能通过 frontmatter `writes_tracker_calendar: true` 与 `visible_with_capabilities` 声明。
4. **渠道解耦与最小上游钩子（清单第 21、24 条）**：Google 协议归 `google_calendar.py`，飞书协议归 `feishu_calendar.py`，`tracker_calendar.py` 只做授权、受管标记与分派；上游 `src/server/services/automations/lifecycle.py` 仅留 1 行 `DALTON-HOOK(earnings-calendar-binding)` 调用；零新增数据库迁移。
5. **运维脚本分层（清单第 26 条）**：Everflow 生产切换手册归 `scripts/dalton/ops/prod/EARNINGS_CALENDAR_CUTOVER_RUNBOOK.md`，通用探针归 `scripts/dalton/ops/gws_migration_probe.py`，独立核心脚本在 `scripts/standalone/`。

---

## 6. Richard 现有任务切换、持久化入口与运维清理

### 6.1 一次切换步骤（第 4 步发布窗口内执行）

1. **暂停并排空旧任务**：暂停 Richard 现有财报任务，运行 `gws_migration_probe.py drain --target calendar --wait-seconds 60` 确认在途执行与宿主机锁为 0。
2. **核对账号、子日历与远端事件**：确认 Richard 个人 Google 日历处于 `connected`、已授写权限且对原生产子日历具备 `owner` 角色；通过后端检查核对原 `state/richard-earnings/watchlist.json` 中未来 `confirmed` 与待删事件 ID 均存在于该账号同一子日历。
3. **确定目标任务并执行持久化更新**（常规 REST 更新会在 `src/server/models/automation.py:505-506` 剥掉 `scope` 与 `user_id`）：
   - **情形 A（原任务归属 Richard 个人 `user_id`）**：运维迁移命令调用持久化层 `src/server/database/automation.py:738`（`update_automation`），在同一条 `automation_id` 上一次更新 `name="dalton-my-earnings-calendar"`、`scope="personal"`、`workspace_id`（Richard 本人 Home UUID）、`instruction`（固定指向 `dalton-earnings-calendar-sync`）与 `metadata.earnings_calendar`；
   - **情形 B（原任务归属公司主体 `system:dalton-company`）**：在持久化层停用归档旧公司任务，并为 Richard 在本人 Home 创建 `scope="personal"` 的新个人任务 `dalton-my-earnings-calendar`。
4. **旧事件原地补标（保留远端事件 ID）**：使用目标 `automation_id`，对第 2 步已核实的未来 `confirmed` 与待删远端 Google 事件执行原地补写受管标记（在原事件 description 追加 `Created by Dalton earnings tracker | automation_id=<目标 automation_id>`，完整保留原远端事件 ID），使运行时统一只认新标记。
5. **拷贝账本与恢复前核对**：将核对后的 `watchlist.json` 拷贝至 Richard 本人 Home 的 `state/earnings-calendar-sync/<目标 automation_id>/watchlist.json` 并补齐 `binding: {automation_id, provider: "google", calendar_id, provider_account_id}`；**恢复任务前**核对迁移前后远端事件 ID 列表完全一致，运行一次直连 `earnings_sync`（无 `plan`）连通检查后恢复任务；首跑核对零重复新建、零误删。
6. **删除旧环境变量与旧转发**：从生产与测试 `.env` 删除 `DALTON_TRACKER_CALENDAR_OWNER_ID` 与 `DALTON_TRACKER_CALENDAR_AUTOMATION_ID` 并重启 `backend`；`gws` 本体与宿主机 `DALTON_GCAL_CALENDAR_ID` 按 2027-01-31 节点统一退役并归档 `~/.config/gws/`。

### 6.2 已删除旧设计项与存量迁移对照

以下旧字段、旧机制与备选项已在本版删除（仅用于存量代码清理与历史对照）：

- 删除 `watchlist_owner_user_id` 与 `watchlist_source`（个人任务属主取 `automation.user_id`，名单来源由 `tickers` 是否为空决定）；
- 删除模型可见的 `earnings_health_check` 动作（合并进 `earnings_sync` 省略 `plan` 的检查分支）；
- 删除 `CRC32` 错峰、固定三项重确认、每 10 家公司 75 分钟门槛与「上一轮零错误才准迁移」硬门槛；
- 删除 `dalton_kind` 写入（财报任务省略该键，并由服务端组装路径直接写入并锁死 `scope="personal"`）；
- 删除 `release: everflow_only` 备选方案（统一按共享技能 + 能力门控发行）；
- 删除「对话会话里执行本地 `init`」「账本缺失报错退出」与「运行时保留旧受管标记兼容分支」。

---

## 7. 分步实施计划（4 步，每步 ≤ 10 文件、各自可单独合并）

前 3 步均为增量演进，旧路由、两个单属主环境变量、`DALTON_GCAL_CALENDAR_ID` 兜底与 `dalton_office` 旧转发保持原样，Richard 现有任务持续运行；第 4 步一次完成切换并清理全部单属主旧代码及调用方。

### 第 1 步：核心后端增量新增（10 个生产文件）

**目标**：建立双渠道适配器（含 `owner` 校验）、通用写入入口（含 `plan` 绑定比对）、单一受控动作 `earnings_sync`、服务端固定组装（单任务 `dalton-my-earnings-calendar` + 五项守卫含回退保护）、双名单渲染；旧路径保持原样。

1. `src/dalton/report_skills.py`（新增 `writes_tracker_calendar` 声明与判定）
2. `src/dalton/integrations/google_calendar.py`（Google 财报适配器：Calendar REST v3 `accessRole == "owner"` 列表/复核与每周同步 `events` 读写、迁移补标；对话里手动改日历用官方 MCP 加确认卡）
3. `src/dalton/integrations/feishu_calendar.py`（飞书财报适配器：Calendar v4 `role == "owner"` 列表/复核 + list/create/delete）
4. `src/dalton/integrations/tracker_calendar.py`（新增通用入口 `execute_earnings_calendar_sync`、含 `automation_id` 受管标记、`plan` 绑定比对、`personal_integration_capability` 分派、复用 `lock_report_execution` + `check_execution_identity` 校验，以及五项固定字段共用守卫 `guard_earnings_calendar_binding_write`；旧单属主函数暂保留）
5. `src/dalton/tools/calendar_tools.py`（仅新增自动任务受控动作 `earnings_sync` 与 `list_calendars` 的 `owner_only` 过滤）
6. `src/dalton/watchlist/task_owner.py`（支持个人财报任务与 `external` 成员，按 `automation.user_id` 或 `tickers` 经 `normalize_tickers_input` 与 `infer_market`/`infer_ticker_market` 渲染隔离文件；`_is_company_home_workspace` 保持原样）
7. `src/dalton/tools/director_tools.py`（`dalton_schedule_automation` 仅新增 `calendar_provider`、`calendar_id`、`tickers` 三参数）
8. `src/dalton/autonomy/schedule.py`（`schedule_dalton_automation_helper` 单点放行本人交互轮次在本人 Home 服务端固定组装单条财报任务 `dalton-my-earnings-calendar`、直接写入 `scope="personal"`、按绑定定位改绑，并调用 `guard_earnings_calendar_binding_write` 守护五项固定字段）
9. `src/server/services/automations/lifecycle.py`（在 `create_automation` / `update_automation` 仅留 1 行 `DALTON-HOOK(earnings-calendar-binding)` 调用 `guard_earnings_calendar_binding_write`，同时覆盖 REST 与自动化文件更新并保留 `scope="personal"`）
10. `src/dalton/services/automation_recycle.py`（`rollback_automation` 调用 `guard_earnings_calendar_binding_write`，回退时保持五项固定字段当前值、仅回退其余字段）

**验收测试命令**：
```bash
.venv/bin/python -m pytest -q -p no:cacheprovider -n 2 \
  tests/unit/dalton/test_tracker_calendar_s4.py \
  tests/unit/dalton/test_report_skill_declarations.py \
  tests/unit/dalton/watchlist/test_batch4_owner_and_richard.py

# 数据库集成测试（需显式测试库变量与 -m integration）
TEST_DB_HOST=127.0.0.1 TEST_DB_PORT=5432 TEST_DB_NAME=langalpha_test \
  .venv/bin/python -m pytest -q -p no:cacheprovider -m integration \
  tests/integration/dalton/test_tracker_calendar_gate_db.py
```

### 第 2 步：通用技能定稿 + 按人写权限与断开账本（8 个生产文件）

**目标**：交付 `dalton-earnings-calendar-sync` 技能与按任务隔离账本脚本（首轮自动初始化），开放全体成员经已有 `is_calendar_write_authorized` 授权与按人断开记录（保留 `_tracker_context.tracker_calendar_id` 键）；旧任务零中断，新用户与核心安装可端到端验证。

1. `plugins/dalton/skills/dalton-earnings-calendar-sync/SKILL.md`
2. `plugins/dalton/skills/dalton-earnings-calendar-sync/references/setup-and-troubleshoot.md`
3. `plugins/dalton/skills/dalton-earnings-calendar-sync/references/source-rules.md`
4. `plugins/dalton/skills/dalton-earnings-calendar-sync/scripts/earnings_calendar_sync.py`
5. `src/dalton/services/user_integrations_oauth.py`（开放全体成员个人日历写权限，暂留 `is_tracker_calendar_owner` 供旧路径使用）
6. `src/dalton/app/integrations_router.py`（开放全体成员日历写授权并支持 `owner_only` 候选列表，暂留旧路由符号至第 4 步一并清理）
7. `src/dalton/services/user_integrations_lifecycle.py`（兄弟行仅按 `granted_scopes` 收敛；断开按 `(user_id, provider)` 记录 `_tracker_context` 并保留 `tracker_calendar_id` 键）
8. `src/dalton/services/integration_data_purge.py`（按人标记 `tracker_reconcile_needed`）

**验收测试命令**：
```bash
.venv/bin/python -m pytest -q -p no:cacheprovider -n 2 \
  tests/unit/dalton/test_personal_calendar_write_auth.py \
  tests/unit/dalton/test_user_integrations_purge_r1.py \
  tests/unit/dalton/test_dalton_registry_core_package.py \
  tests/unit/dalton/test_agentturn_earnings_calendar_sync.py

TEST_DB_HOST=127.0.0.1 TEST_DB_PORT=5432 TEST_DB_NAME=langalpha_test \
  .venv/bin/python -m pytest -q -p no:cacheprovider -m integration \
  tests/integration/dalton/test_user_integrations_purge_db.py
```
*(核心安装三态验收纳入本步单测：两项日历能力均关时入口直接拒绝、仅开 Google、仅开飞书，且无研究宿主可建任务与运行。)*

### 第 3 步：前端设置页清理 + 切流手册与文档就位（10 个文件）

**目标**：清理设置页单属主专属控件、旧文案与废弃错误码，同步更新切换手册、运维文档与设置地图，为第 4 步切换窗口做好准备。

1. `web/src/pages/Settings/panels/dalton/PersonalIntegrationsCard.tsx`
2. `web/src/lib/dalton/personalIntegrationsApi.ts`
3. `web/src/locales/daltonIntegrations/zh-CN.json`
4. `web/src/locales/daltonIntegrations/en-US.json`
5. `scripts/dalton/research_runtime/scripts/feishu_mail_proxy_codes.py`（删除已无前端消费的 `tracker_calendar_write_owner_only`）
6. `scripts/dalton/ops/prod/EARNINGS_CALENDAR_CUTOVER_RUNBOOK.md`
7. `docs/dalton/OPERATIONS.md`
8. `docs/dalton/features/google-workspace-official.md`
9. `src/dalton/settings_registry.yaml`
10. `plugins/langalpha_service/skills/langalpha-doc/references/settings-map.md`

**验收测试命令**：
```bash
cd web && pnpm exec vitest run \
  src/pages/Settings/panels/dalton/__tests__/PersonalIntegrationsCard.test.tsx \
  src/components/dalton/__tests__/IndustryRadarQuickAdd.test.tsx \
  src/lib/dalton/__tests__/reportProfileCatalog.test.tsx
```

### 第 4 步：一次切换 Richard + 清理单属主旧代码、全部调用方与旧技能（10 个文件）

**目标**：按 §6.1 完成 Richard 暂停排空、持久化更新（含 `scope="personal"`）、旧事件原地补标、账本拷贝与恢复前核对后，一次合并清除所有单属主旧代码、两个环境变量、全部导入调用方、旧官方转发与旧技能目录（`gws` 本体保留至 2027-01-31）。

1. `src/dalton/settings.py`（删除两个单属主环境变量读取函数）
2. `src/dalton/services/user_integrations_oauth.py`（删除 `is_tracker_calendar_owner` 与 `is_tracker_calendar_write_authorized`）
3. `src/dalton/app/integrations_router.py`（清除 `is_tracker_calendar_owner` / `is_tracker_calendar_write_authorized` 导入与单属主 403 分支）
4. `src/dalton/integrations/tracker_calendar.py`（删除 `authorize_tracker_calendar_execution`、旧单属主路径与 `DALTON_GCAL_CALENDAR_ID` 兜底）
5. `src/dalton/app/tracker_calendar_router.py`（删除单属主路由与旧官方转发端点，仅留 `legacy_gws` 至 2027-01-31）
6. `scripts/dalton/research_runtime/host_connectors/office.py`（删除已无调用方的 `official_mcp` 转发分支）
7. `scripts/dalton/ops/gws_migration_probe.py`（移除旧函数导入与旧环境变量默认，改 `--user-id` 与 `--provider` 直调后端检查、`drain` 按声明式技能查全量任务）
8–10. 删除旧技能目录 `plugins/dalton/skills/dalton-richard-earnings/{SKILL.md,scripts/richard_earnings.py,references/watchlist_universe.json}`（连同删除旧脚本里的事件生成）

**验收测试命令**：
```bash
.venv/bin/python -m pytest -q -p no:cacheprovider -n 2 \
  tests/unit/dalton/test_tracker_calendar_migration_r1.py \
  tests/unit/dalton/test_tracker_calendar_s4.py \
  tests/unit/dalton/test_personal_calendar_write_auth.py \
  tests/unit/dalton/test_verify_release_scripts_dalton_allowlist.py \
  tests/unit/dalton/test_b3_skills_data_map_prompts_migration.py \
  tests/unit/dalton/test_feishu_mail_and_batch2_s1.py
```

---

## 8. 端到端实测验收与风险边界

### 8.1 最终实测验收清单

上线前按序完成以下 7 项真实链路核验：
1. **外部成员对话建任务**：外部成员在本人 Home 通过一次对话创建个人财报任务（验证显式 `tickers` 与空 `tickers` 覆盖列表），核验任务名为 `dalton-my-earnings-calendar`、`scope == "personal"`、落在本人 Home、费用记入本人；
2. **Google 官方接口写入与改期**：完成 1 次真实新增、1 次改期（删旧建新），验证正文含 `automation_id` 且零参会人/静默通知；
3. **飞书官方接口写入与改期**：完成 1 次真实新增、1 次改期，验证同套受管标记与静默通知；
4. **同目标幂等重跑**：相同目标连续运行两次，核验零重复建日程（含模拟远端已建、本地未 `commit` 的重试恢复）；
5. **换目标改绑与运行中保护**：从原目标改绑至另一子日历或另一渠道，核验新目标从空账本写入、旧目标日程保留并提示，且旧 `plan` 在运行中改绑时被拒绝写入新目标；
6. **核心安装三态**：分别在「两项能力均关」「仅开 Google」「仅开飞书」下验证入口拒绝/放行及无研究宿主运行；
7. **Richard 迁移核对**：**恢复任务前**核对原地补标后的迁移前后远端事件 ID 完全一致；**首跑**核对零重复新建、零误删。

### 8.2 风险与范围边界

1. **Google 未验证应用 100 用户上限**：Everflow 生产应用累计授权上限 100 人，Google 日历使用人数接近 80 人时提前提交 Google OAuth 审核；飞书走企业自建应用 OAuth，与 Google 上限独立。
2. **飞书应用权限前置**：需在飞书开放平台开通并发布 `calendar:calendar.event:create/update/delete`，缺权限时复用 `classify_feishu_write_error`（`99991672` / `99991679`）提示。
3. **多人重复检索成本（第一版接受）**：多人覆盖同一公司时各自独立核查，后续可加只读「周度官方披露日共享缓存」（按 `(ticker, scan_week)` 命中），日历写入与账本仍按人隔离。
4. **本期范围边界**：`legacy_gws` 维持现有单属主形态至 2027-01-31 整体退役；网页「自动化」页与 `la automations` 首版维持通用任务状态管理（查看、暂停、恢复、删除）；断开连接后远端已建日程保持原状，由用户按需自行清理。
