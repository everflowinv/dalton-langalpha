# 管理员通过研究总监创建与修改公司公共任务（Lane 249 设计）

## 1. 背景与现状核实

团队自动化目录（`src/dalton/services/company_task_read.py:1-125`）包含两类公司公共任务：

1. **数据 / 脚本任务（`engine_kind="script"`）**：由 Manifest（任务清单文件，`plugins/dalton_data/data_jobs/manifest.yaml`）静态声明，运行配置存于表 `dalton_data_task_defs`（建表于迁移 `src/dalton/migrations/versions/d029_data_tasks.py:48`，公司通知与软删除列扩展于 `src/dalton/migrations/versions/d035_company_automations.py:348-388`），对外标识为 `data:<job_key>`。Chief of Staff（研究总监，运行在用户 `Home` 目录下的全局协调角色）已能通过工具 `dalton_system_jobs`（`src/dalton/tools/director_tools.py:2019-2718`）完成查看、启停、调整时间与推送目标、版本回滚及立即运行。
2. **公司 Agent（智能体）任务（`engine_kind="agent"`）**：存于表 `automations`，固定满足 `scope='company'` 且属主 `user_id=COMPANY_SYSTEM_USER_ID`（常量值 `"system:dalton-company"`，`src/dalton/company_identity.py:18`），对外标识为 UUID（通用唯一识别码）。表级检查约束 `automations_company_owner_check`（`d035_company_automations.py:264-269`）强制绑定 `scope='company'` 与 `COMPANY_SYSTEM_USER_ID`；约束 `automations_company_notify_mode_check`（`d035_company_automations.py:254-256`）强制公司任务使用行级通知存储模式 `notify_storage_mode='task_row'`。

对公司 Agent 任务现有读写链路的核实结果如下：

| 能力项 | 现有代码位置与行为 |
|---|---|
| 列表与修改历史读取 | `list_automations_for_scope` 与 `get_automation_modification_history`（`src/dalton/services/company_automations.py:862-893, 949-1010`）经 `require_company_scope_read_access`（`company_automations.py:787-792`）校验：仅放行无 `computer_id` 的内部成员（`internal`）与管理员（`admin`），外部成员（`external`）无权读取（网页端 `web/src/pages/Automations/Automations.tsx:292-296` 同步隐藏公司任务分组）；携带 `computer_id` 的 CLI（命令行工具）电脑令牌请求一律返回 HTTP（超文本传输协议）403。 |
| 网页端修改 / 暂停 / 恢复 | REST（表述性状态转移接口）路由 `PATCH /api/v1/automations/{automation_id}`、`POST .../pause`、`POST .../resume`（`src/server/app/automations.py:572-816, 924-1028`）委托 `update_company_agent`、`pause_company_agent`、`resume_company_agent`（`src/dalton/services/company_agent_writes.py:332-549`），内部成员与管理员均可调用。 |
| 网页端软删除 / 恢复 / 回滚 | `DELETE /api/v1/automations/{automation_id}` 等路由（`src/server/app/automations.py:835-918`）调用入口 `delete_task`、`restore_task`、`rollback_task`（`src/dalton/services/automation_recycle.py:1677-1777`），经 `_agent_mode`（`automation_recycle.py:1656-1666`，复用 `require_company_scope_read_access`）授权内部成员与管理员，底层由 `soft_delete_automation`、`restore_automation`、`rollback_automation`（`automation_recycle.py:641-782, 785-985, 1068-1370`）落库。 |
| 网页端推送目标修改 | `PATCH /api/v1/dalton/company-automations/{automation_id}/notify`（`src/dalton/app/router.py:3914-3935`）调用 `update_company_automation_notify`（`src/dalton/services/company_automations.py:1016-1367`），仅限管理员更新 `notify_enabled` 与 JSONB（PostgreSQL 二进制 JSON 存储类型）列 `notify_routes`。登记表 `src/dalton/settings_registry.yaml:1315-1326`（`automations.company_notify`）当前标为 `excluded`。 |
| 新建入口现状 | 全栈尚无新建入口：模块级前置校验函数 `_refuse_retired_agent_mode`（`src/server/models/automation.py:472-485`）、`lifecycle.create_automation`（`src/server/services/automations/lifecycle.py:693-694`）、`auto_db.create_automation`（`src/server/database/automation.py:332-333, 413`）及研究总监个人调度辅助函数 `schedule_dalton_automation_helper`（`src/dalton/autonomy/schedule.py:1203-1214`）均显式拦截 `scope='company'` 与 `COMPANY_SYSTEM_USER_ID`。 |

---

## 2. 设计目标与产品规则映射

1. **管理员对话式全生命周期管理**：管理员在与研究总监对话时，可发起公司 Agent 任务的新建（`create`）、修改（`update`：名称、说明、指令、触发时间、模型与推理强度、行级推送开关与目标、个人观察名单负责人）、暂停（`pause`）、恢复（`resume`）与软删除（`delete`）。
2. **先展示后确认**：每次写操作先由服务端完成预检、冻结规范化载荷并向管理员展示变更摘要卡片，经管理员在网页会话明确批准后，仅按服务端冻结快照落库。
3. **真实操作人审计**：所有写入复用 `automation_history_context`（`src/dalton/services/company_automations.py:94-175`）与 `build_create_history_columns` / `prepare_update_history_columns`（`src/dalton/database/company_automations.py:844-1125`），`audit_history` 的 `actor_user_id` 以及表列 `created_by`、`updated_by`、`deleted_by` 均记为该管理员本人，任务属主 `user_id` 保持为 `COMPANY_SYSTEM_USER_ID`。
4. **分级读写边界**：
   - **内部非管理员成员（`internal`）、无人值守自动任务回合（属主为内部成员或管理员）、渠道内非管理员内部成员发起的对话**：只读（可调用 `list` / `get` 查看公司 Agent 任务，任何写动作均在预检阶段拦截）。
   - **外部成员（`external`）**：遵循平台既有团队隔离边界（`require_company_scope_read_access` 在 `company_automations.py:787-792`、`Automations.tsx:292-296` 及 `system_jobs.py:2360`），公司公共任务含团队内部提示词与群路由，对外部成员隐藏且无权读写；外部成员在研究总监中仅通过个人工具读取自身任务。

---

## 3. 工具形态与提示词设计

### 3.1 选型：新增研究总监专属工具 `dalton_company_tasks`

对比扩展现有工具与独立新增工具两种方案：

- **现有 `dalton_schedule_automation`（`src/dalton/tools/director_tools.py:1617-2016`）**：同时挂载于 `chief_of_staff`（`src/dalton/tools/__init__.py:281`）与工作区 `analyst`（分析师角色，`src/dalton/tools/__init__.py:405`），专用于 `dalton-*` 前缀的个人或覆盖单元任务，同步返回 JSON 字符串，无软删除、行级推送及交互确认流。
- **现有 `dalton_system_jobs`（`director_tools.py:2019-2718`）**：同样挂载于双角色（`src/dalton/tools/__init__.py:283, 407`），管理宿主机运维任务 `ops-*`、个人 `Home` 汇总、清单脚本任务 `data:<job_key>`，以及用 `company:<TICKER>` 表示的**单家上市公司研究跟踪工作区**。其中 `company` 指被研究股票标的，与 `scope='company'` 的团队公共任务语义正交。

因此采用**新增独立服务端直连工具 `dalton_company_tasks`**（置于新建文件 `src/dalton/tools/company_task_tools.py`），在 `DALTON_TOOL_REGISTRY`（`src/dalton/tools/__init__.py`）中的注册属性为：

- `roles = _COS_ONLY`（仅研究总监挂载，`analyst` 工具集与 `tests/unit/llms/request_lock.json` 保持零变动）；
- `min_tier = "non_external"`（对 `internal` 与 `admin` 挂载，对 `external` 直接隐藏）；
- `capability = CORE_CAPABILITY`、`setting_gate = "autonomy"`（所有开启自治调度的部署形态均可管理公司 Agent 任务）。

同时完成两项运行态登记：
1. **免等待电脑门控**：因该工具只访问服务端 PostgreSQL 数据库，在 `src/ptc_agent/agent/agent.py` 挂载后调用 `asset_gate.free_of_computer(["dalton_company_tasks"])`（遵循 `src/server/AGENTS.md:28`），免于等待沙箱同步门控 `AssetGateMiddleware`。
2. **Claude Code（基于外部 CLI 运行的对话图模式）卡片路由登记**：在 `src/tools/secretary/_commands.py:71-90` 的 `_CARDS` 字典中登记 `"dalton_company_tasks": frozenset({"create", "update", "pause", "resume", "delete"})`。使 `waits_for_user`（`src/ptc_agent/agent/claude_code/agent.py:63-71`）经 `puts_card` 仅将 5 个写动作路由至可先执行 `StandingApprovalMiddleware` 冻结快照并支持中断恢复的 `_HOLDS` 节点，只读 `list` / `get` 直接放行。

### 3.2 参数契约

工具采用单层扁平参数，注入上下文参数对模型隐藏，返回 LangGraph（智能体状态图框架）的 `Command` 对象：

| 参数名 | 类型 | 适用动作与校验规则 |
|---|---|---|
| `action` | `Literal["list", "get", "create", "update", "pause", "resume", "delete"]` | 必填。`list` / `get` 为只读；其余 5 个为写动作，需管理员身份与网页确认卡片批准。 |
| `automation_id` | `str \| None = None` | `get` / `update` / `pause` / `resume` / `delete` 必填，须为有效 UUID。若传入 `data:<job_key>`，返回明确引导改用 `dalton_system_jobs`。 |
| `status` | `Literal["active", "paused", "disabled", "attention"] \| None = None` | `list` 可选状态筛选。直接查询 `automations` 表的 Agent 专用分页路径（常规状态调 `company_auto_db.list_automations_for_scope_db(scope="company", ...)`，`database/company_automations.py:167-242`；`attention` 调 `company_data_db.list_company_attention_agent_rows(...)`，`company_task_read.py:380-384`），先筛公司 Agent 行再分页，避免与脚本任务混排漏项或受脚本清单校验阻塞。 |
| `limit` / `offset` | `int = 50` / `int = 0` | `list` 可选分页参数（`limit` 范围 1–100）。 |
| `name` | `str \| None = None` | `create` 必填，`update` 可选；去除首尾空白后 1–255 字符。 |
| `description` | `str \| None = None` | `create` / `update` 可选任务说明；`update` 传 `""` 清空。 |
| `instruction` | `str \| None = None` | `create` 必填，`update` 可选；非空任务执行提示词。 |
| `trigger_type` | `Literal["cron", "once"] \| None = None` | `create` 默认 `"cron"`。已有任务的 `trigger_type` 遵循 `AutomationUpdate._keeps_the_stored_kind`（`src/server/models/automation.py:649-662`）保持创建时的类型不可跨类修改（传入相异类型或跨类时间字段直接拒绝，需更换触发类型时新建任务）。 |
| `cron_expression` | `str \| None = None` | `trigger_type="cron"` 时使用，经 `_ScheduleFields._cron_parses`（`src/server/models/automation.py:410-417`）校验语法与步长，并由 `AutomationScheduler.calculate_first_run`（`src/server/services/automation_scheduler.py:383-388`）计算下次触发时间。 |
| `next_run_at` | `str \| None = None` | `trigger_type="once"` 时使用，ISO 8601（国际标准日期时间格式）字符串。对齐 `src/server/services/automations/file.py:581-588`：先经 `run_time`（`models/automation.py:290-302`）拒绝纯日期字符串；若解析出的 `datetime` 无时区偏移，显式绑定任务 `timezone`（而非交由 `_ScheduleFields._utc_when_naive` 当作 UTC），再经 `future_run`（`models/automation.py:305-316`）校验晚于当前时间并转为带偏移的规范 ISO 字符串冻结。提交落库前再次调用 `future_run` 复验仍处未来。 |
| `timezone` | `str \| None = None` | IANA（互联网号码分配局标准时区标识，如 `"Asia/Shanghai"`）名称，经 `region_zone`（`models/automation.py:268-277`）校验；`create` 缺省取 `get_dalton_settings().autonomy.timezone`，`update` 缺省保留原值。 |
| `llm_model` | `str \| None = None` | 系统或团队模型目录中的模型标识；`create` 缺省存 `None`（继承部署默认模型），`update` 传 `""` / `"default"` / `"clear"`（对齐 `director_tools.py:1688-1692`）恢复默认模型。仅接受系统或团队目录中的活跃模型，排除个人 BYOK（Bring Your Own Key，用户自带密钥）自定义模型。 |
| `reasoning_effort` | `str \| None = None` | 推理强度档位（`ReasoningLevel`：`none`、`minimal`、`low`、`medium`、`high`、`xhigh`、`max`，`src/llms/reasoning.py:25`）；`update` 传 `""` / `"default"` / `"clear"`（对齐 `director_tools.py:1693-1697`）映射为 `effort_set=True, raw_effort=None` 交由 `_reconcile_reasoning_effort`（`src/server/services/automations/lifecycle.py:451, 540-542`）清空覆盖。 |
| `notify_enabled` | `bool \| None = None` | 行级完成推送开关；`create` 默认 `True`，`update` 可选。 |
| `notify_routes` | `list[str] \| None = None` | 行级完成推送目标列表（如 `feishu:chat:oc_*`、`feishu:user:ou_*`、`discord:channel:*`、`discord:user:*`、`weixin:user:*`），最多 20 个，传 `[]` 清空；具备 `CapabilityId.CHANNEL_GATEWAY` 时启用，校验规则与网页端 `update_company_automation_notify`（`company_automations.py:1063-1082`）完全一致。 |
| `watchlist_owner_user_id` | `str \| None = None` | 个人观察名单负责人 `user_id`（供 `richard-coverage-weekly` / `richard-earnings` 技能读取指定成员覆盖池），`update` 传 `""` 清空。 |
| `workspace_id` | `str \| None = None` | `create` 可选指定归属 `COMPANY_SYSTEM_USER_ID` 的独立工作区 UUID；省略时预检自动派生 ≤80 字符工作区名并在落库时同事务创建公司专属工作区。 |

### 3.3 工具说明（Prompt Surface）

遵循 `src/tools/AGENTS.md:168`（工具说明本身即研究总监的完整提示词面，无需在 `chief_of_staff.md.j2` 或 `prompts.yaml` 重复添加系统提示词钩子）：参数说明集中写在文档字符串 `Args:` 段（参数签名保持裸类型注解，避免 `Annotated` 与 `Args:` 产生双份描述）；`Returns:` 保持单行选择信号加一句拒绝后的处理要求：

```python
"""查看或管理公司公共 Agent 定时任务（`scope="company"`，属主 `system:dalton-company`）。
清单数据脚本任务（`data:*`）请用 `dalton_system_jobs`；个人或单股覆盖任务请用 `dalton_schedule_automation`。

权限与确认约束：内部成员与管理员可调用 `list` / `get` 查看；`create` / `update` / `pause` / `resume` / `delete` 仅限管理员在交互对话中调用，每次写操作均弹出确认卡片，由管理员在网页批准后生效。已有任务的 `trigger_type` 创建后保持不变；`notify_routes` 最多 20 个有效推送目标；`llm_model` 仅限系统或团队目录中的活跃模型。

Args:
    action: 操作类型：`list`（分页列表）、`get`（详情与最近执行）、`create`（新建）、`update`（修改字段或推送）、`pause`（暂停）、`resume`（恢复）、`delete`（移入回收站）。
    automation_id: 目标公司 Agent 任务 UUID（除 `list` / `create` 外必填）。
    status: `list` 可选筛选：`active`、`paused`、`disabled`、`attention`。
    limit: `list` 每页条数（1–100，默认 50）。
    offset: `list` 分页偏移量（默认 0）。
    name: 任务名称（`create` 必填，`update` 可选，最长 255 字符）。
    description: 任务简要说明（可选，`update` 传空串清空）。
    instruction: 任务运行时执行的完整提示词指令（`create` 必填，`update` 可选）。
    trigger_type: `create` 触发方式：`cron`（默认，周期执行）或 `once`（单次执行）；已有任务保持原类型。
    cron_expression: 标准 5 段 Cron 表达式（`trigger_type="cron"` 时使用）。
    next_run_at: 含具体时刻的单次运行 ISO 8601 时间（`trigger_type="once"` 时使用，须在未来，无偏移时按任务 `timezone` 解释）。
    timezone: IANA 区域时区名（`create` 默认 `Asia/Shanghai`，`update` 省略保留原值）。
    llm_model: 系统或团队目录模型名（`create` 省略用默认模型，`update` 传 `"clear"` 恢复默认）。
    reasoning_effort: 推理强度档位 `none` / `minimal` / `low` / `medium` / `high` / `xhigh` / `max`（`update` 传 `"clear"` 清空覆盖）。
    notify_enabled: 是否开启任务完成推送（`create` 默认 `True`）。
    notify_routes: 完成推送目标列表（如 `feishu:chat:oc_*`、`feishu:user:ou_*`、`discord:channel:*`，最多 20 个，传 `[]` 清空）。
    watchlist_owner_user_id: 观察名单类技能绑定的在职内部成员或管理员 `user_id`（`update` 传空串清空）。
    workspace_id: `create` 可选指定已有公司属主独立工作区 UUID；省略时自动创建同名公司工作区。

Returns:
    包含 `ok`、任务配置详情、`config_version` 或拒绝原因的 JSON ToolMessage。若返回 `user_declined` 或 `forbidden*`，直接向用户说明结果并停止重试同一写调用。
"""
```

---

## 4. 权限判定、令牌隔离与多进程锁内复验

### 4.1 入口身份、自动回合识别与分级边界

调用人 `caller_user_id` 唯一通过 `_extract_run_identity(config)`（`src/dalton/tools/knowledge_tools.py:48-62`）从服务端注入的 `RunnableConfig["configurable"]["user_id"]` 提取。

**无人值守自动回合判定（复用真实服务端回合标记，双点拦截）**：
执行器启动自动回合时向 `configurable` 注入 `automation_execution_id`（`src/server/services/automation_executor.py:1106-1108`），续跑或恢复时由 `src/server/handlers/chat/ptc_run.py:724-738` 继承恢复 `automation_execution_id` 与 `turn_origin_automation_id`。据此复用 `src/dalton/tools/report_delivery_tools.py:77-94` 的判定逻辑并纳入 `turn_origin_automation_id`，定义共用函数 `is_unattended_automation_turn(config)`：当 `configurable` 中存在非空 `automation_execution_id`、非空 `turn_origin_automation_id`、`platform == "automation"` 或 `surface.platform == "automation"` 任一项时判定为自动回合。该检查在**中间件生成确认快照前**（通过 `langgraph.config.get_config()` 读取当前回合配置）与**工具执行/恢复入口**（含 `/retry` 重跑）两处同时执行，确保自动回合既不落库也不挂出待确认卡片。

各身份与场景的读写矩阵如下：

| 调用场景 | 判定方式 | `list` / `get` | `create` / `update` / `pause` / `resume` / `delete` |
|---|---|---|---|
| 管理员交互对话（网页或渠道） | `get_dalton_auth_mode() != "oss"`（`src/dalton/settings.py:841-851`）、`await get_user_tier(caller_user_id) == "admin"`（`src/dalton/access_tiers.py:861-880`）且 `is_unattended_automation_turn` 为假 | 允许 | 允许预检并发起确认卡片 |
| 无密码 OSS（开源单机无密码部署模式） | `get_dalton_auth_mode() == "oss"`（Everflow 使用 `"supabase"`、独立核心安装默认 `"local"`，两者均具可验证登录会话） | 允许 | 工具入口与快照预检首步直接返回 `oss_auth_mode_unsupported`（零弹窗、零落库） |
| 内部非管理员成员（网页或渠道） | `get_user_tier(caller_user_id) == "internal"` | 允许 | 预检阶段直接返回 `forbidden_admin_only`（零弹窗、零落库） |
| 无人值守自动任务回合（含续跑/重试） | `is_unattended_automation_turn(config)` 为真且调用者为 `internal` / `admin` | 允许（便于总监日报汇总） | 快照生成与工具恢复执行两处均直接返回 `automation_turn_read_only` |
| 外部成员（`external`） | 挂载层 `min_tier="non_external"` 隐藏；执行层 `get_user_tier == "external"` 兜底 | 返回 `forbidden` | 返回 `forbidden` |

### 4.2 与 `computer_id` 403 规则的协调

- **沙箱 CLI 隔离保持原判**：HTTP 路由层的 `require_company_scope_read_access`（`company_automations.py:787-792`）与 `update_company_automation_notify`（`company_automations.py:1049`）保留 `principal.computer_id is not None -> 403`，确保沙箱电脑令牌（`lac1.*`，在 `src/dalton/dalton.yaml:16-17` 中默认关闭）无法访问公司公共任务。
- **服务端进程内直调**：研究总监工具在后端 Python 进程内执行，直接调用服务层函数。写动作恢复执行前，由 `checkpoint_handler._verify_web_confirm_resume`（`src/server/handlers/checkpoint_handler.py:487-527`）在 HTTP 入口核验当前请求来自真实浏览器登录会话（`principal.auth == "session"`，无 `X-Service-Token`，且无 `request.platform` / `request.external_thread_id`）。

### 4.3 多 Worker 下管理员撤权 `FOR SHARE` 互斥与账号状态权威复验

生产后端以多进程（`--workers N`）运行，`src/dalton/access_tiers.py:55, 62` 设有 5 秒进程本地角色缓存 `_role_cache`（`ROLE_CACHE_TTL_S = 5.0`），且在 PostgreSQL 默认 Read Committed（读已提交事务隔离级别）下，普通无锁 `SELECT`（如 `get_user_role`，`src/dalton/auth/roles.py:176-205`）仍允许另一 Worker 在本事务提交前并发完成管理员降级或删行。同时，`read_standing`（`src/server/services/account.py:147-199`）默认使用 5 分钟缓存（`recheck=False`），且当外部账号服务不可达导致 `standing.account is None` 时，属性 `standing.suspended`（`account.py:94-97`）在无封禁提示时会返回 `False`。

为彻底消除上述两条竞态路径并避免持数据库锁发起网络请求，写操作分两步执行权威复验：

1. **进数据库事务前——组织账号状态穿透复验（`answered_only=True` 拒绝回退旧状态与未知结果）**：
   - 当部署开启团队组织校验（`membership.teams_door_open()` 为真，`account.py:176`；本地 `local` 部署下该门控为假，零外部请求）时，复用现有严格授权用法（`src/server/services/features.py:232`）调用 `standing = await read_standing(actor_user_id, recheck=True, answered_only=True)`（`account.py:147-199`、`src/server/services/membership.py:305-344, 432-435`）：
     - `recheck=True` 穿透常规缓存向认证服务发起实时核验；`answered_only=True` 在认证服务请求失败或处于失败后的暂停期（`paused`，`membership.py:552-570`）时跳过旧 `last_known` 记录回退，直接返回 `None`（不写入请求级共享缓存）；
     - 若 `standing.suspended` 为真，直接拒绝并返回 `forbidden_account_suspended`；
     - 若 `standing.account is None`（认证服务失败、处于失败暂停期或响应无法解析），按失败关闭原则直接拒绝并返回 `account_standing_unavailable`（提示账号状态暂时无法核验，请稍后重试）。
2. **写事务内——对 `dalton_user_roles` 角色行加 `FOR SHARE`（PostgreSQL 行级共享锁）并持有至事务提交**：
   - 无密码 `oss` 部署已在入口拒绝写操作；在 `supabase` 与 `local` 模式下，写事务内参照 `src/dalton/monitors/db.py:890-920`（`_resolve_live_tier_in_cur`）执行 `_lock_and_assert_admin_role(cur, actor_user_id)`，在事务游标上加锁读取：
     ```sql
     SELECT tier FROM dalton_user_roles WHERE user_id = %s FOR SHARE
     ```
   - 现有角色降级函数 `set_user_role`（`src/dalton/auth/roles.py:280-284`）与删除角色函数 `delete_user_role`（`roles.py:361-365`）均对目标管理员行获取 `FOR UPDATE`（PostgreSQL 行级排他锁）。本事务持有的 `FOR SHARE` 锁一直保持到 `COMMIT`，与并发降级/删角色严格串行互斥：若对方先锁并降级，本事务等待后读到非 `"admin"`（或无行）立即回滚并返回 `forbidden_admin_revoked`；若本事务先锁，降级事务排队至本事务合法提交后再执行。

---

## 5. 创建时的默认值与服务层事务契约

### 5.1 新建默认值一览

| 字段 / 资源 | 默认值与生成规则 | 代码依据 |
|---|---|---|
| `user_id` / `scope` | 固定 `COMPANY_SYSTEM_USER_ID`（`"system:dalton-company"`）、`scope = "company"`；预检阶段预先分配稳定的任务主键 `planned_automation_id = str(uuid4())` 冻结进快照。 | 满足 `automations_company_owner_check`（`d035_company_automations.py:264-269`）；锁外先调 `ensure_company_system_identity()`（`src/dalton/company_identity.py:188`）幂等初始化公司系统用户行。 |
| 工作区 `workspace_id` 与名称派生 | 省略时：在**发卡前预检阶段**将任务 `name`（上限 255 字符）裁剪至 ≤72 字符、避让保留目录名，通过 `checked_workspace_name`（上限 `WORKSPACE_NAME_MAX_CHARS = 80` 字符，`src/server/database/workspace_names.py:101-114`）并结合公司主体已有工作区名去重生成 `planned_workspace_name`，直接在确认卡片展示；执行阶段先在锁外调 `WorkspaceManager.get_instance().ensure_primary_computer(COMPANY_SYSTEM_USER_ID, default_name=planned_workspace_name)`（`src/server/services/computer_manager/_machines.py:220-265`）确保主电脑记录就绪，再在已持有 `lock_user_automations(COMPANY_SYSTEM_USER_ID)` 的外层事务连接 `db_conn` 上调用 `create_workspace_on_computer(..., on_workspace_inserted=..., conn=db_conn)`（`src/server/database/workspace.py:865-1072`）在**同一数据库事务**中创建公司独立工作区并插入任务，提交后调用 `WorkspaceManager.get_instance().resolve_binding`（`src/server/services/workspace_manager.py:350`）。显式传入 `workspace_id` 时，校验工作区存在、归属 `COMPANY_SYSTEM_USER_ID` 且非公司共享 `Home`。 | 1. 同事务回调 `on_workspace_inserted` 保证任务插入失败时工作区一并回滚，零孤立工作区；<br>2. 非 `Home` 独立工作区由 `turn_route`（`src/server/services/turn_runtime.py:95-109`）分配 `analyst` 角色，且满足 `prepare_company_task_watchlist_input`（`src/dalton/watchlist/task_owner.py:689-711`）隔离文件写入要求。 |
| 模型与推理强度 | `llm_model = None`（继承部署默认模型），`reasoning_effort = None`。显式指定模型时在 `acquire_catalog_shared_lock(db_conn)`（`src/dalton/database/team_model_catalog.py`）下调用 `assert_model_not_retired_under_lock(..., allow_custom=False)` 与 `_reconcile_reasoning_effort`（同 `company_agent_writes.py:399-425` 与 `lifecycle.py:451, 540-554`）。 | 仅采用系统或团队目录中的活跃模型；`update` 传 `"clear"` 转为 `raw_effort=None` 安全清空覆盖。 |
| 推送配置 | `notify_storage_mode = "task_row"`（固定）、`notify_enabled = True`（默认开启）、`notify_routes = []`（默认空列表）、`delivery_config = {}`。传入 `notify_routes` 时复用网页端 `update_company_automation_notify` 同一校验规则（`is_valid_dalton_notify_target` 格式核验与去重、上限 20 个，`company_automations.py:1063-1082`）。 | 满足 `automations_company_notify_mode_check`（`d035_company_automations.py:254-256`），网页与对话行为一致。 |
| `file_name` 冲突处理 | 在事务级咨询锁 `auto_db.lock_user_automations(COMPANY_SYSTEM_USER_ID, conn=db_conn)`（`src/server/database/automation.py:703`）保护下调用 `auto_db._free_file_name(COMPANY_SYSTEM_USER_ID, name, conn=db_conn)`（`automation.py:262`）生成 `<slug>.json`、`<slug>-2.json`……并对唯一索引 `idx_automations_user_file_name`（`WHERE deleted_at IS NULL`）保留最多 `_FILE_NAME_ATTEMPTS = 5` 次（`automation.py:250`）Savepoint（数据库事务保存点）重试（同 `automation.py:421-482`）。 | 多个同名公司任务或软删除同名任务并存时自动递增后缀。 |
| 调度与容错运行参数 | `trigger_type = "cron"`、`timezone = get_dalton_settings().autonomy.timezone`（`"Asia/Shanghai"`）、`thread_strategy = "new"`、`status = "active"`、`failure_count = 0`、`max_failures = 3`；`once` 任务同步写入 `metadata.once_schedule_at`（对齐写入处 `src/server/database/automation.py:352-355` 与读取处 `src/dalton/database/company_automations.py:578-583`）。 | 与现有自动化执行器及表列契约一致。 |
| 预算与无人值守现金保底 | `ensure_company_system_identity()`（`company_identity.py:28-34, 188-218`）仅幂等初始化 `dalton_budget_config` 的 `daily_cap_usd`（默认 `100.00` 美元，`dalton.yaml:95`）、`default_task_cap_usd` 与 `timezone`，保持 `unattended_cash_daily_cap_usd` 列为空；运行时由 `resolve_user_budget_config`（`src/dalton/budget/service.py:485-513`）经 `default_unattended_cash_daily_cap_usd`（`budget/service.py:475-482`）优先采用管理员已保存的数据库覆盖值，未设置时回退读取 `budget.company_unattended_cash_daily_cap_usd`（`10.00` 美元，`dalton.yaml:98`）。 | 无需改动预算种子 SQL，完整兼容现有现金保底覆盖与回退机制。 |
| 个人观察名单负责人 `watchlist_owner_user_id` | 默认空置。显式传入时调用 `validate_watchlist_owner_candidate(uid, conn=db_conn)`（`src/dalton/watchlist/task_owner.py:179-250`）校验其为在职 `admin` 或 `internal` 人类成员后写入 `metadata["watchlist_owner_user_id"]`。若缺省且指令命中 `automation_uses_owner_watchlist`（`task_owner.py:122-141`），预检仍正常发卡，仅在卡片中标注「观察名单负责人：未绑定（运行时将跳过个人观察名单）」。 | 与运行时 `prepare_company_task_watchlist_input`（`task_owner.py:673-686`）宽松跳过语义对齐，避免指令提及技能名时多挡一轮。 |

### 5.2 新函数隔离、同连接删除与无死锁加锁次序

为保持网页端现有内部成员操作权限（`update_company_agent`、`pause_company_agent`、`resume_company_agent`、`delete_task`）零变化，研究总监侧全部通过 `src/dalton/services/company_agent_writes.py` 中的**管理员专用新函数**落库，并严格遵守锁序：

1. **新建（`create_company_agent_for_admin`）与 `AutomationFile` 统一锁序**：
   - 先按冻结主键 `planned_automation_id` 查询 `automations`：若存在归属 `COMPANY_SYSTEM_USER_ID` 且 `created_by == actor_user_id` 的记录（例如前一次执行已提交，但 Worker 在写检查点前退出后触发 `/retry`，见 `src/server/app/threads/messaging.py:2473-2505`），直接幂等返回该记录。
   - **与 `AutomationFile` 保存路径统一锁序**：现有自动化虚拟文件保存路径 `AutomationFile`（`src/ptc_agent/agent/backends/db_json_route.py:616-631` → `src/server/services/automations/file.py:829-834, 997-999`）在公司主体上按 **先 `acquire_catalog_shared_lock` → 再 `auto_db.lock_user_automations(COMPANY_SYSTEM_USER_ID)` → 后 `lock_user_writes(cur, COMPANY_SYSTEM_USER_ID)`** 加锁。自动建工作区路径严格对齐同一顺序：
     1. 锁外先调 `ensure_company_system_identity()`、`read_standing(actor_user_id, recheck=True, answered_only=True)` 与 `ensure_primary_computer(COMPANY_SYSTEM_USER_ID, ...)` 取得 `computer_id`（不在咨询锁内做电脑分配或外部网络调用）；
     2. 开启外层单事务连接 `db_conn`，依次获取：`acquire_catalog_shared_lock(db_conn)`（指定模型时）→ `dalton_user_roles FOR SHARE`（复验管理员）→ **`auto_db.lock_user_automations(COMPANY_SYSTEM_USER_ID, conn=db_conn)`**；
     3. 在同一连接 `db_conn` 上调用 `create_workspace_on_computer(COMPANY_SYSTEM_USER_ID, planned_workspace_name, computer_id, workspace_id=planned_workspace_id, on_workspace_inserted=_insert_cb, conn=db_conn)`（`src/server/database/workspace.py:865-1072`；遇 `WorkspaceNameTaken` 在 ≤80 字符内递增 `-2`、`-3` 重试）：内部 `folder_allocation(computer_id, conn=db_conn)`（`src/server/database/workspace_folders.py:613-626`）加入 `db_conn` 事务后获取 **`lock_user_writes(cur, COMPANY_SYSTEM_USER_ID)`**（`workspace.py:922`），插入工作区并在同事务回调 `_insert_cb(db_conn, ws_row)`（`workspace.py:1070-1071`，此时两把锁均已按序持有）中执行 `insert_company_agent_automation_in_tx(db_conn, automation_id=planned_automation_id, workspace_id=ws_row["workspace_id"], ...)`。任一步失败整笔回滚，零孤立工作区；提交后调 `WorkspaceManager.get_instance().resolve_binding`（`workspace_manager.py:350`）。
   - **指定已有工作区路径**：在单事务连接 `db_conn` 上按次序获取：`acquire_catalog_shared_lock(db_conn)`（指定模型时）→ `dalton_user_roles FOR SHARE` → `auto_db.lock_user_automations(COMPANY_SYSTEM_USER_ID, conn=db_conn)` → `SELECT user_id, status FROM workspaces WHERE workspace_id = %s::uuid FOR SHARE`（核对归属公司主体且非共享 `Home`）→ `insert_company_agent_automation_in_tx`。
2. **合并更新（`update_company_agent_for_admin`）**：
   - 锁外完成 `read_standing(actor_user_id, recheck=True, answered_only=True)`；单事务 `db_conn` 按次序获取：`acquire_catalog_shared_lock(db_conn)`（涉及 `llm_model` 时）→ `dalton_user_roles FOR SHARE` → `SELECT ... FROM automations WHERE automation_id = %s::uuid FOR UPDATE`。锁内执行 `assert_locked_company_agent`（`company_agent_writes.py:109-124`）、单次触发时间 `future_run` 复验、模型与观察名单负责人复验，并将任务字段与 `notify_enabled` / `notify_routes` 合并传入 `prepare_update_history_columns`，只递增一次 `config_version`。
3. **暂停、恢复与同连接软删除（`pause_company_agent_for_admin` / `resume_company_agent_for_admin` / `delete_company_agent_for_admin`）**：
   - 锁外完成 `read_standing(actor_user_id, recheck=True, answered_only=True)`；开启单事务 `db_conn`，先对 `dalton_user_roles` 取 `FOR SHARE` 锁核验管理员身份，随后**在同一连接 `conn=db_conn` 上**分别调用：
     - 暂停 / 恢复：`pause_company_agent(..., conn=db_conn)`（`company_agent_writes.py:471`）/ `resume_company_agent(..., conn=db_conn)`（`company_agent_writes.py:512`）；
     - 软删除：直接调用接受 `conn` 参数的 `soft_delete_automation(automation_id, actor_user_id=actor_user_id, expected_config_version=version, owner_user_id=None, company=True, conn=db_conn)`（`src/dalton/services/automation_recycle.py:641-782`，在 psycopg3 中自动复用外层连接保存点），沿用其版本冲突校验、未启动执行跳过（`lock_unfinished_executions`）及 `action="delete"` 审计写入，避免外层先锁任务行再调不传 `conn` 的 `delete_task` 造成跨连接自阻塞死锁。

上述锁序中，所有路径在 `COMPANY_SYSTEM_USER_ID` 上的咨询锁顺序严格统一为 **`acquire_catalog_shared_lock` → `lock_user_automations` → `lock_user_writes`**（与 `AutomationFile` 完全同向），且 `dalton_user_roles` 仅按单个操作者 `user_id` 取共享锁 `FOR SHARE`，与 `set_user_role` / `delete_user_role` 严格单向无环。

---

## 6. 确认流程详设

### 6.1 确认机制选型对比

仓库现有三种审批机制，对比如下：

1. **`cli_approval.py`（`src/server/dependencies/cli_approval.py`）**：面向沙箱内 `la` CLI 持电脑令牌发起的跨机 HTTP 请求，而 Dalton 默认已关闭电脑令牌（`computer_cli_tokens.enabled: false`，`src/dalton/dalton.yaml:16-17`），与服务端直连工具路径相异。
2. **`publish_report` 审稿队列（`src/dalton/publish/service.py`）**：面向研究报告正式发布的异步多角色审阅队列，流程过重。
3. **`hitl_confirm`（基于 HITL〔Human-in-the-Loop，人工介入确认〕与 LangGraph `interrupt()`〔工作流图执行中断原语〕）+ `StandingApprovalMiddleware` 快照冻结 + `confirm_token` + `WEB_CONFIRM_ACTION_TYPES` 显式校验分支 + `DALTON_NOTIFY_APPROVAL_TYPES`（选定方案）**：
   - **选定理由**：与研究总监现有的 `dalton_report_delivery_set`（`src/dalton/tools/report_delivery_tools.py:384-410`）及工作区/观察名单确认（`src/tools/secretary/approvals.py:734-795`）同构。复用 `StandingApprovalState.approval_snapshots`（持久化在 LangGraph PostgreSQL 检查点中）冻结规范化预检载荷，**零新增数据库表、零新增 SSE（Server-Sent Events，服务端单向事件流）事件类型**，直播流与历史回放自动渲染统一的内联审批卡片 `ToolApprovalCard`（`web/src/pages/ChatAgent/components/ToolApprovalCard.tsx:47`）。

### 6.2 快照冻结、前端令牌格式与恢复校验契约

1. **发卡前快照冻结与 `action_req` 携带令牌（`StandingApprovalMiddleware.aafter_model`）**：
   - 模型提出 `dalton_company_tasks` 写动作后、工具执行前（含标准图与经 `_CARDS` 路由的 Claude Code 图），中间件调用 `build_company_task_confirmation_snapshot(user_id, call)`：
     - 先核对 `get_dalton_auth_mode() != "oss"` 与 `not is_unattended_automation_turn(get_config())`；若为无密码 OSS、自动回合、非管理员或参数校验未通过，返回 `None`，由工具直接返回结构化错误 `ToolMessage`；
     - 预检通过时，构造规范化写入载荷 `frozen_plan`（含 `tool_call_id`、`caller_user_id`、`action`、`automation_id`〔`create` 为预分配的 `planned_automation_id`〕、`expected_config_version`、规范化后的目标字段及 `planned_workspace_name`），计算 SHA-256（256 位安全哈希摘要算法）摘要 `confirm_token = compute_company_task_confirm_token(frozen_plan)`；
     - 构造传给 `hitl_confirm("dalton_company_task_write", card_payload)` 的卡片字典 `card_payload`：**必须同时包含 `"tool_call_id": tool_call_id` 与 `"confirm_token": confirm_token`**（与快照中的 `confirm_token` 完全相同，对齐 `src/dalton/tools/report_delivery_tools.py:193-210`），并将 `{"tool_call_id": tool_call_id, "confirm_token": confirm_token, "frozen_plan": frozen_plan, "card_payload": card_payload}` 一并存入检查点私有状态 `approval_snapshots[tool_call_id]`。
2. **卡片字段展示（`action_req["type"] = "dalton_company_task_write"`）**：
   - **`create`**：标题「新建公司公共任务」，`args` 展示任务名称、执行工作区（显式工作区名或预检派生的 ≤80 字符 `planned_workspace_name`）、调度规则（Cron + 时区或带偏移单次运行时间）、模型与推理强度、推送开关与目标、观察名单负责人（未绑定且命中观察名单技能时提示运行时跳过）、指令全文。
   - **`update`**：标题「修改公司公共任务」，`args` 展示任务名称、基准配置版本 `v{expected_config_version}`，并逐项列出本次发生变化的字段「原值 → 新值」对照。
   - **`pause` / `resume` / `delete`**：标题分别为「暂停公司公共任务」「恢复公司公共任务」「删除公司公共任务（移入回收站）」，展示任务名称、当前调度时间、推送目标概览与基准配置版本 `v{expected_config_version}`。
3. **正常批准走通的完整端到端路径（发卡 → 前端缓存与回传 → `_verify_web_confirm_resume` 显式校验 → 工具执行快照）**：
   1. **中断展开写入 `action_req`**：工具调用 `hitl_confirm("dalton_company_task_write", snap["card_payload"])`（`src/tools/secretary/_commands.py:55`），将 `card_payload` 展开为中断请求 `action_requests[0]`（即 `action_req`），其中 `action_req["type"] == "dalton_company_task_write"`、`action_req["tool_call_id"] == tool_call_id` 且 **`action_req["confirm_token"] == confirm_token`**。
   2. **前端读取并缓存令牌**：前端识别 `'dalton_company_task_write'` 属于 `DALTON_NOTIFY_APPROVAL_TYPES`（`web/src/pages/ChatAgent/session/interrupts/toolApprovalCard.ts:13-18`），`buildToolApprovalState`（`toolApprovalCard.ts:92-104`）与 `toolApprovalCards`（`toolApprovalCard.ts:178-199`）从 `request.confirm_token` 取出非空令牌并存入 `ToolApprovalState.confirmToken` 与 `DecisionTarget.confirmToken`。
   3. **前端点击批准回传令牌**：管理员点击「批准」时，`buildToolApprovalResumeEntry`（`web/src/pages/ChatAgent/session/interrupts/answerBoard.ts:59-77`）将缓存的令牌写入 **`answers[iid].decisions[0].confirm_token`**（并对 `attempt` 目标同步写入 `order_decisions`）。
   4. **恢复网关 `_verify_web_confirm_resume` 显式分支校验**：`'dalton_company_task_write'` 列入 `WEB_CONFIRM_ACTION_TYPES`（`src/server/handlers/checkpoint_handler.py:305-323`）。前置步骤完成浏览器会话、发起人一致与挂起中断 `pending_by_id` 校验后，拒绝应答（`_is_reject_answer`）直接放行；批准应答进入 `checkpoint_handler.py:603-615` 旁（通用 `_snapshot_matches_action` 之前）的**显式专属分支**，调用 `verify_company_task_interrupt_resume(action_req, answers[iid], snapshot=snapshots.get(tool_call_id), principal=principal, raw_request=raw_request)`：
      - 调用 `check_verifiable_web_login_session(principal, raw_request)`（`src/dalton/services/report_delivery.py:2124-2150`）核验可验证网页登录会话；
      - 核对检查点 `snapshot` 存在且 `snapshot["tool_call_id"] == action_req.get("tool_call_id")`、`snapshot["confirm_token"] == action_req.get("confirm_token")`（若缺失或不相等，将应答改写为 `HITLResponse(decisions=[HITLDecision(type="approve")], scope_changed=True)` 终结陈旧卡片）；
      - 从同一路径 **`answers[iid].decisions[0].confirm_token`**（兼容字典与 `HITLResponse` 模型实例）读取回传令牌，核对其非空、等于 `snapshot["confirm_token"]` 且等于按 `snapshot["frozen_plan"]` 当场重算的 `compute_company_task_confirm_token`（缺失或不符抛 HTTP 403 `confirm_token_mismatch`）；全部通过时保持原批准应答不变（`scope_changed` 为假）进入图恢复。
   5. **工具恢复落库**：`hitl_confirm`（`_commands.py:59-65`）读到 `not response.get("scope_changed")` 且 `decisions[0].get("type") == "approve"`，返回 `(True, hitl_response)`；`dalton_company_tasks` 忽略模型原始参数，仅读取 `approval_snapshot(state, tool_call_id)["frozen_plan"]`，再次校验非自动回合且 `hitl_response["decisions"][0]["confirm_token"] == compute_company_task_confirm_token(frozen_plan)` 后，调用 §5.2 的 `*_for_admin` 函数完成落库。
   - **一次性执行保障**：SHA-256 `confirm_token` 绑定调用人、调用 ID、动作、基准版本与规范化载荷；单次执行由检查点 `pending_by_id` 中断消费语义（`src/server/utils/checkpoint_helpers.py:241-258`）、现有任务的 `expected_config_version` CAS（Compare-And-Swap，比较并交换原子乐观并发控制）以及新建任务的稳定 `planned_automation_id` 幂等重放共同保障。

### 6.3 超时、拒绝与并发冲突处理

- **等待时长与过期保护**：中断状态保存在 PostgreSQL 检查点中跨重启有效。若等待期间其他成员已在网页端修改、暂停或删除了该任务，批准时 `expected_config_version` CAS 校验返回版本冲突提示请管理员重新发起；若为 `once` 单次任务且批准时预定时间已过，提交前 `future_run` 复验拒绝落库并提示重新指定未来时间。
- **管理员拒绝**：工具直接读取 `approval_snapshots` 冻结快照消费 `hitl_confirm`，通过 `decline_command`（`src/tools/secretary/_commands.py:101-109`）返回取消结果，实时流与历史回放一致显示「已拒绝」，数据库零改动。

### 6.4 渠道（飞书 / Discord / 微信）交互行为

- **非管理员在渠道发起**：内部非管理员成员可正常调用 `list` / `get` 查看；发起写请求时在预检阶段直接文字回复仅限管理员修改公司公共任务。外部成员无权读写。
- **管理员在渠道发起**：研究总监完成预检后触发 `dalton_company_task_write` 中断。`classify_interrupt_for_channel`（`src/dalton/channel_action_tokens.py:670`）对未列入 L1/L2 白名单的类型已默认返回 `L3`（仅网页确认），无需修改后端分类器；仅在渠道网关 `WEB_ONLY_ACTION_LABELS`（`integrations/dalton-channel-gateway/src/orchestrator.ts:239-250`）补充 `dalton_company_task_write: "管理公司公共任务"`，网关即自动向管理员回复会话网页深链 `${webBaseUrl}/chat/t/${threadId}`，由管理员在浏览器会话中审阅完整指令与推送变更后点击批准。

---

## 7. 分离原则与 `DALTON-HOOK` 登记清单

### 7.1 形态与能力门控

严格遵循仓库分离原则，业务代码只读取 `src.dalton.capabilities`（运行能力）与 `src.dalton.profile`（部署形态）：

- **工具主体能力**：`dalton_company_tasks` 挂载于 `CORE_CAPABILITY`（`src/dalton/capabilities.py:43`）并受 `setting_gate="autonomy"` 控制，使 `everflow`（旗舰版）与 `core`（独立核心版）管理员均可通过研究总监管理公司公共 Agent 任务。
- **渠道推送子能力**：工具内对非空 `notify_routes` 的校验与写入通过 `has_capability(CapabilityId.CHANNEL_GATEWAY)`（`capabilities.py:110`）门控；无渠道网关的 `core` 环境保持 `notify_routes = []`，传入非空目标时返回能力说明，零外部网关依赖。
- **设置登记表同步**：将 `src/dalton/settings_registry.yaml:1318`（`automations.company_notify`）更新为 `cos: tool:dalton_company_tasks`，并按 `tests/unit/dalton/test_settings_registry.py:2673-2679` 对 `min_tier="non_external"` 工具的守卫要求补齐非空 `note` 字段（说明内部成员与管理员可通过该工具读取，仅管理员经网页确认卡片可修改公司任务推送配置）。

### 7.2 上游文件 `DALTON-HOOK` 清单（精简至 5 处最小必需点）

核心逻辑全部置于 Dalton 自有目录；不触碰提示词模板与 `channel_action_tokens.py`，仅在 5 个上游文件单点接入 `DALTON-HOOK(company-tasks-cos)` 并在 `scripts/dalton/check_hooks.sh` 的 `ALLOWED_HOOKS` 中登记：

| 上游文件路径 | 钩子标识 | 改动摘要（单点最小接入） |
|---|---|---|
| `src/tools/secretary/_commands.py` | `DALTON-HOOK(company-tasks-cos)` | `_CARDS` 登记 `"dalton_company_tasks"` 的 5 个写动作，使 Claude Code `waits_for_user` 走可冻结快照并支持恢复的 `_HOLDS` 节点。 |
| `src/tools/secretary/approvals.py` | `DALTON-HOOK(company-tasks-cos)` | `StandingApprovalMiddleware.aafter_model` 收集 `dalton_company_tasks` 写调用并调用 `src.dalton` 预检函数写入 `approval_snapshots`。 |
| `src/server/handlers/checkpoint_handler.py` | `DALTON-HOOK(company-tasks-cos)` | `WEB_CONFIRM_ACTION_TYPES` 加入 `"dalton_company_task_write"`，`_verify_web_confirm_resume` 增加显式分支校验快照与 `decisions[0].confirm_token`。 |
| `src/ptc_agent/agent/agent.py` | `DALTON-HOOK(company-tasks-cos)` | 为 `dalton_company_tasks` 登记 `asset_gate.free_of_computer`。 |
| `web/src/pages/ChatAgent/session/interrupts/toolApprovalCard.ts` | `DALTON-HOOK(company-tasks-cos)` | `DALTON_NOTIFY_APPROVAL_TYPES` 集合加入 `'dalton_company_task_write'`，驱动卡片渲染与回传 `decisions[0].confirm_token`。 |

---

## 8. 分步实施计划

保持 3 步交付，**第 2 步严格先于第 3 步上线**（确保安全恢复校验与前端卡片在工具开放前已就位），每步约 1 小时、10 个文件以内，无需新增数据库迁移，每步均可独立合并上线：

### 第 1 步：服务层公司 Agent 任务创建、合并更新、同连接软删除与锁内 `FOR SHARE` 管理员复验（4 个文件）

- **交付内容**：在 Dalton 自有目录补齐管理员专用公司 Agent 任务读写函数（新建含稳定 UUID 幂等重放、与 `AutomationFile` 同序先锁 `lock_user_automations` 再经 `create_workspace_on_computer(..., conn=db_conn)` 同事务建工作区、现有任务单版本合并更新、同连接 `soft_delete_automation` 软删除、Agent 专用分页读取、`dalton_user_roles FOR SHARE` 与 `read_standing(recheck=True, answered_only=True)` 权威复验）。不改动现有网页端函数签名与行为，不暴露新工具，可单独上线。
- **修改 / 新增文件**：
  1. `src/dalton/database/company_automations.py`（新增 `insert_company_agent_automation_in_tx`，写入 `scope='company'`、`user_id=COMPANY_SYSTEM_USER_ID`、`notify_storage_mode='task_row'` 与 `v1` `audit_history`，支持稳定主键重放与 `_free_file_name` Savepoint 重试）
  2. `src/dalton/services/company_agent_writes.py`（新增 `create_company_agent_for_admin`、`update_company_agent_for_admin`、`pause_company_agent_for_admin`、`resume_company_agent_for_admin`、`delete_company_agent_for_admin`、`list_company_agents_for_cos`、`get_company_agent_for_cos` 及锁内角色 `FOR SHARE` / 账号状态复验辅助）
  3. `tests/unit/dalton/test_company_agent_writes.py`（覆盖创建默认值、≤80 字符工作区名派生与同事务回滚无孤儿、稳定 UUID 幂等重放、同连接软删除无死锁、`FOR SHARE` 并发撤权互斥、预置有效 `last_known` 下模拟认证服务失败或失败暂停期由 `read_standing(recheck=True, answered_only=True)` 拒绝写入、`once` 时区赋予与提交前过期复验、Agent 独立分页，以及真实 PostgreSQL 下自动建工作区创建事务与 `COMPANY_SYSTEM_USER_ID` 名下 `AutomationFile` 保存事务的双事务并发锁序无死锁验证）
  4. `docs/dalton/features/automations.md`（同步补充公司 Agent 任务管理员服务入口与事务契约说明）
- **验收方法**：
  - `uv run pytest tests/unit/dalton/test_company_agent_writes.py -v --tb=short`
  - `scripts/dalton/check_hooks.sh --strict --audit`

### 第 2 步：HITL 快照、`checkpoint_handler` 显式校验、Claude Code 路由、前端卡片与渠道深链（9 个文件，先于第 3 步上线）

- **交付内容**：打通 `"dalton_company_task_write"` 的快照生成（含自动回合拦截与稳定 UUID 预分配）、`checkpoint_handler` 显式恢复分支（读取 `decisions[0].confirm_token` 并重算快照哈希）、`_CARDS` Claude Code 路由登记、前端 `ToolApprovalCard` 类型注册及渠道网关 `L3` 深链文案。因工具尚未挂载，单独上线无外部入口变化。
- **修改 / 新增文件**：
  1. `scripts/dalton/check_hooks.sh`（`ALLOWED_HOOKS` 注册 `"company-tasks-cos"`）
  2. `src/dalton/services/company_task_approval.py`（新增：`is_unattended_automation_turn`、`build_company_task_confirmation_snapshot`、`compute_company_task_confirm_token`、`verify_company_task_interrupt_resume`）
  3. `src/tools/secretary/_commands.py`（`DALTON-HOOK(company-tasks-cos)`：`_CARDS` 登记 `dalton_company_tasks` 的 5 个写动作）
  4. `src/tools/secretary/approvals.py`（`DALTON-HOOK(company-tasks-cos)`：`StandingApprovalMiddleware.aafter_model` 冻结 `dalton_company_tasks` 写调用快照）
  5. `src/server/handlers/checkpoint_handler.py`（`DALTON-HOOK(company-tasks-cos)`：`WEB_CONFIRM_ACTION_TYPES` 加入 `"dalton_company_task_write"`，并在 `_verify_web_confirm_resume` 增加显式专属分支）
  6. `integrations/dalton-channel-gateway/src/orchestrator.ts`（`WEB_ONLY_ACTION_LABELS` 新增 `dalton_company_task_write: "管理公司公共任务"`）
  7. `web/src/pages/ChatAgent/session/interrupts/toolApprovalCard.ts`（`DALTON-HOOK(company-tasks-cos)`：`DALTON_NOTIFY_APPROVAL_TYPES` 加入 `'dalton_company_task_write'`）
  8. `web/src/pages/ChatAgent/session/interrupts/__tests__/toolApproval.test.ts`（验证 `action_req.confirm_token` 驱动直播/回放卡片缓存并经 `decisions[0].confirm_token` 回传）
  9. `tests/unit/dalton/test_company_task_approval.py`（新增：验证 `card_payload` 写入 `action_req["confirm_token"]`、`puts_card` 仅命中 5 个写动作、无密码 `oss` 与自动回合快照拦截、`checkpoint_handler` 显式分支正常批准走通/篡改 403/缺快照 `scope_changed`、拒绝落定）
- **验收方法**：
  - `uv run pytest tests/unit/dalton/test_company_task_approval.py -v --tb=short`
  - `cd web && pnpm test src/pages/ChatAgent/session/interrupts/__tests__/toolApproval.test.ts && pnpm typecheck`
  - `scripts/dalton/check_hooks.sh --strict --audit`

### 第 3 步：`dalton_company_tasks` 工具挂载、`AssetGate` 登记、设置登记表闭环与多进程端到端验收（5 个文件）

- **交付内容**：实现并挂载 `dalton_company_tasks` 至研究总监，恢复执行强制只落库冻结快照并二次拦截自动回合，更新设置登记表 `automations.company_notify`（含 `note`），完成多进程与跨渠道端到端验收。
- **修改 / 新增文件**：
  1. `src/dalton/tools/company_task_tools.py`（新增：实现 `dalton_company_tasks` 7 个动作、分级读写门卫、自动回合双点拦截与只执行快照载荷的 `hitl_confirm` 流程）
  2. `src/dalton/tools/__init__.py`（`DALTON_TOOL_REGISTRY` 注册 `dalton_company_tasks`）
  3. `src/ptc_agent/agent/agent.py`（`DALTON-HOOK(company-tasks-cos)`：将 `dalton_company_tasks` 加入 `asset_gate.free_of_computer`）
  4. `src/dalton/settings_registry.yaml`（`automations.company_notify` 更新 `cos: tool:dalton_company_tasks` 并补齐 `note` 说明 `non_external` 成员范围）
  5. `tests/unit/dalton/test_company_task_tools.py`（新增：覆盖管理员全动作端到端正常批准与拒绝、Claude Code 模式发卡/批准/拒绝、无密码 `oss` 入口拒写、内部成员只读拒写、外部成员无权读写、自动回合与续跑只读拒写、渠道非管理员只读拒写、Core 形态无网关兼容性）
- **验收方法**：
  - 单测与契约门禁：`uv run pytest tests/unit/dalton/test_company_task_tools.py tests/unit/dalton/test_settings_registry.py tests/unit/dalton/test_core_capabilities_gate.py tests/unit/llms/test_request_lock.py -v --tb=short`
  - 多进程（`--workers 2`，遵循 `src/server/AGENTS.md:39`）与真实路径集成验收：
    1. **双 Worker 并发撤权与重复批准**：Worker 1 发卡后，在 Worker 2 将操作者降级为 `internal`，再在网页点批准验证返回 `forbidden_admin_revoked` 且数据库零写入；正常批准落库后重放同一 `hitl_response` 验证返回 409 `scope_changed`。
    2. **写入提交后重跑幂等**：模拟 `create` 落库提交后检查点写入前中断，调用 `/retry` 验证按 `planned_automation_id` 幂等返回同一条公司任务，无重复任务或重复工作区。
    3. **渠道发起后网页批准**：管理员在飞书/Discord 发起新建或修改，验证网关通过默认 `L3` 分支回复带中文标题「管理公司公共任务」的网页深链，打开深链在浏览器会话批准后落库生效且 `audit_history.actor_user_id` 记为该管理员；非管理员在渠道发起验证只读拒写。
  - 代码规范与钩子审计：`make lint && scripts/dalton/check_hooks.sh --strict --audit`

---

> **同名工作区冲突（第 1 步实现要求）**：外层事务持锁调用 `create_workspace_on_computer` 时，若名称唯一索引冲突，回滚保存点后用同一连接 `db_conn` 查询占用者并按后缀重试，不另借连接（单连接池下另借连接会等到超时）；验收补「两张同名待批卡片依次批准」用例。

## 9. 已知边界

- **确认卡片等待期间团队模型目录变更**：卡片已冻结推理强度后，若另一位管理员在批准前更改了该模型的提供方或可用档位，写入按当时目录归一化推理强度；显式改动档位的请求在不一致时要求重新确认，未改档位的请求可能随目录变化被清空。此情形需要两位管理员在同一时段分别操作目录与任务，属罕见情况。

以下场景在生产环境中已有既有机制兜底或受跨系统物理边界决定，保持最小设计，不额外叠加规则：

1. **外部组织认证服务与本地 PostgreSQL 提交之间的短暂窗口**：当部署开启外部组织门控（`teams_door_open()`）时，锁前 `read_standing(actor_user_id, recheck=True, answered_only=True)` 实时核验认证服务并在失败或失败暂停期拒绝回退旧 `last_known`；因组织封禁状态存于外部认证服务而非本地数据库表，在 `recheck=True` 返回后经首次主电脑记录检查、数据库锁等待至本地 SQL `COMMIT` 的短暂窗口内若外部恰好封禁，属于跨系统固有物理边界（本地角色降级/移除则由表 `dalton_user_roles` 的 `FOR SHARE` 行锁严格互斥）。
2. **无沙箱提供方部署下的自动建工作区**：公司主体首次自动创建独立工作区时，`ensure_primary_computer(COMPANY_SYSTEM_USER_ID)` 依赖部署已配置可自动创建容器的沙箱提供方（`builds_computers(config.sandbox)`）；若纯手工 SSH 机器部署未开启容器沙箱提供方，会抛出 `NeedsComputer` 并向管理员返回清晰提示。
3. **回收站恢复与历史版本回滚**：`dalton_company_tasks` 提供高频的 `delete`（软删除进回收站）；从回收站恢复（`restore`）与按历史版本号回滚（`rollback`）继续在网页端「自动化 → 回收站 / 修改历史」（`src/dalton/services/automation_recycle.py:785-1370`）操作。
4. **软删除任务关联的公司专属工作区生命周期**：任务移入回收站时保留其归属 `COMPANY_SYSTEM_USER_ID` 的停止态独立工作区，保障网页端从回收站恢复任务后历史文件与线程上下文完好可用。
5. **价格触发器与迁移冻结期任务**：研究总监工具聚焦时间调度（`cron` 与 `once`），价格异动提醒继续由个人工作区任务承担；历史迁移处于 `_MIGRATION_FREEZE_STAGES`（`{"frozen", "rollback_frozen", "switching"}`，`company_agent_writes.py:39`）的行由 `assert_locked_company_agent`（`company_agent_writes.py:109-124`）统一返回 409 保护。
6. **显式启用电脑令牌部署下的内部成员只读访问**：Dalton 默认关闭电脑令牌（`computer_cli_tokens.enabled: false`，`dalton.yaml:16-17`）；在显式启用电脑令牌的部署里，内部成员经电脑令牌发起并获批的研究总监回合可调用 `list` / `get` 只读列出公司任务（内部成员在网页端本就具备同等读权限，且所有写操作仍需网页登录会话确认卡片批准）。
7. **不含 `order_decisions` 的跨轮旧批准重放**：网页端提交始终携带 `order_decisions["dalton_company_task_write"]`，无挂起中断时由恢复入口直接返回 `409 scope_changed`；若构造不含 `order_decisions` 的请求在后续审批覆盖快照且无挂起中断后重放，第 3 步工具与第 1 步服务的稳定主键（`planned_automation_id`）及 `expected_config_version` 乐观锁仍保证不会重复写入。
8. **已执行单次任务的无差异时间回传**：已执行的 `once` 任务在 `update` 中原样回传过期计划时间时，预检先执行未来时间校验并返回空，不单独归入「已是目标状态」，属罕见场景。

---

## 10. 已定边界结论

1. **网页端删除与恢复权限保持现状**：网页端 `DELETE /api/v1/automations/{automation_id}` 与回收站恢复（`src/dalton/services/automation_recycle.py:1656-1739`）保持现有内部成员与管理员可操作的行为不变；研究总监侧仅管理员可写与可删的逻辑全部封装在新增的 `*_for_admin` 服务函数中，绝不修改现有 `update_company_agent`、`pause_company_agent`、`resume_company_agent` 或 `delete_task` 的权限与语义。
2. **渠道内采用网页深链确认（`L3`）**：飞书、Discord 等渠道发起的公司公共任务写操作统一采用 `L3` 仅网页确认模式——渠道内完成预检并回复会话网页深链，由管理员在浏览器登录会话中审阅完整指令与推送变更后点击批准。
3. **结构化报告技能（`metadata.report_profile`）公司任务投递另行排期**：本轮 `dalton_company_tasks` 仅管理表 `automations` 行级的完成推送（`notify_enabled` / `notify_routes`，对齐 `update_company_automation_notify`）；调用 `automation_report` 技能的公司公共任务对 `metadata.report_profile` 的支持不在本轮范围内，后续独立排期。
