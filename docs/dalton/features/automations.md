# 自动化与报告投递（Automations）

本文说明 Dalton 自动化任务在个人级与公司级之间的管理机制、系统任务全局视图、任务级思考强度与订阅失败回退、报告配置（`REPORT_PROFILES`）与 `automation_report` 提交工具、执行历史投递状态聚合以及卡片彻底失败后的补充文本告警机制；新增自动化简报类型、配置报告发送群组或排查自动化推送缺失时应阅读本文。

## 1. 自动化分级、思考强度与版本控制

- **公司级与个人级自动化服务（`src/dalton/services/company_automations.py`）**：统一封装个人（Home / 工作区）与公司共享自动化的增删改停及配置审计历史。每次配置更新支持乐观锁版本号校验（版本冲突抛出 `AutomationVersionConflictError`）与审计快照落库；当智能体通过虚拟文件方式执行两步写入时，`FileCoalesceState` 会将同次保存合并为单一配置版本，避免产生碎片化历史记录。`dalton_schedule_automation` 更新任务时保留原任务时区。
- **公司 Agent 任务管理员服务入口与事务契约（`src/dalton/services/company_agent_writes.py`、`src/dalton/database/company_automations.py`）**：
  - 管理员写入口提供 `create_company_agent_for_admin`、`update_company_agent_for_admin`、`pause_company_agent_for_admin`、`resume_company_agent_for_admin` 与 `delete_company_agent_for_admin`（均由服务层自行持有外层数据库事务，提交后再执行 `resolve_binding`），研究总监只读入口提供 `list_company_agents_for_cos` 与 `get_company_agent_for_cos`（按公司 Agent 独立分页并服务内部成员与管理员）；网页端既有 `update_company_agent`、`pause_company_agent`、`resume_company_agent` 与 `delete_task` 保持原有行为与签名。
  - 管理员写入口要求可验证认证模式（`supabase` 或 `local`），新建入口在初始化公司主体与分配主电脑前先执行管理员快速身份校验，进入数据库事务前在组织校验开启时通过 `read_standing(recheck=True, answered_only=True)` 实时核验账号状态，并在写事务内对 `dalton_user_roles` 加 `FOR SHARE` 锁复验 `admin` 身份。
  - 新建落库通过 `insert_company_agent_automation_in_tx` 写入 `scope='company'`、`user_id=COMPANY_SYSTEM_USER_ID`、`notify_storage_mode='task_row'` 与 `v1` 审计历史，支持稳定主键 UUID 幂等重放与 `_free_file_name` 保存点重试；自动创建公司独立工作区时按与 `AutomationFile` 一致的锁序（`acquire_catalog_shared_lock` → `dalton_user_roles FOR SHARE` → `lock_user_automations` → `folder_allocation` / `lock_user_writes`），并在拿到 `folder_allocation` 与 `lock_user_writes` 后于实际插入前复验 `once` 时间处于未来；经 `create_workspace_on_computer(..., conn=db_conn)` 同事务创建工作区并插入任务，遇名称唯一索引冲突时保存点回滚后在传入连接 `db_conn` 上查询占用者并经 `suffixed_name` 保留 `-2`、`-3` 后缀（兼顾 80 字符与 255 字节上限）重试。
  - 合并更新 `update_company_agent_for_admin` 在单事务与单次 `config_version` 递增内统一提交任务字段、观察名单负责人与行级通知配置（非空 `notify_routes` 需启用 `CapabilityId.CHANNEL_GATEWAY`），`once` 单次任务的无偏移时间按任务 `timezone` 绑定并在提交前复验仍处未来；软删除 `delete_company_agent_for_admin` 在持有角色共享锁的同一连接 `db_conn` 上调用 `soft_delete_automation(..., company=True, conn=db_conn)`。
- **公司自动化迁出批次**：迁移 `d035` 新增 `dalton_company_migration_batches` 与扩展 `automations` 表结构，支撑批量把旧调度迁移为统一格式，并按属主或管理权限追踪。
- **任务级思考强度与模型继承**：迁移 `d042` 为 `automations` 增加可空列 `reasoning_effort`，执行器在首轮写入运行元数据并在续跑、唤醒、重试及订阅备用模型间一致继承；自动任务新建的对话保持实际运行的模型（详见 [antigravity-effort-picker.md](./antigravity-effort-picker.md)）。
- **订阅不可用自动回退与无人值守现金保底（`src/dalton/services/automation_subscription_fallback.py`、`src/dalton/llm/unattended_cash_fallback.py`）**：仅对自动任务（含执行器首轮与归属该执行的通知轮）生效，手动对话仍直接报错不自动换模型。主订阅不可用时，优先按用户保存的 `fallback_models` 顺序切换（显式保存空列表 `[]` 关闭回退）；未保存个人备用列表时，依次使用部署默认 `llm.fallback` 链，并跳过故障提供商，结果摘要中附带换模型提示。开启 `DALTON_UNATTENDED_CASH_FALLBACK_ENABLED` 后，全部 `$0` 订阅模型均冷却或失效时，按「`autonomy.unattended_cash_fallback_models`（非空时仅用该列表）→ 属主有效备用链里的按量模型 → 目录其余可见按量模型」顺序选取第一个可用（提供方未禁用、无冷却、同付费人有可用凭据）的按量 API 模型完成回合，并在摘要首行标明选定模型显示名与本次美元花费（详见 [unattended-cash-fallback.md](./unattended-cash-fallback.md)）。
- **按计算机查询执行历史（`d043`）**：迁移 `d043` 为 `automation_executions(conversation_thread_id, created_at DESC, automation_execution_id DESC)` 与 `automations(user_id, workspace_id)` 增加索引，按计算机筛选执行历史时同时包含任务本身或其对话落在该计算机上的记录。
- **系统任务聚合视图（`src/dalton/autonomy/system_jobs.py`）**：汇聚公司任务、Home 例行任务（`HOME_JOB_TITLES` 含财报日历扫描 `dalton-earnings-calendar`、每日晨会 `dalton-director-daily`、每周复盘 `dalton-director-weekly`、数据地图体检 `dalton-data-health`）、宿主机任务与运维任务（`DEFAULT_OPS_JOBS` 含 `ops-db-backup`、`ops-backend-watchdog`），供设置页只读展示。

## 2. 报告配置（`REPORT_PROFILES`）与白名单目标校验

为确保自动化智能体产出的报告只流向经过管理员配置授权的目标会话，`src/dalton/database/automation_reports.py:parse_report_profile` 对每个自动化的 `metadata` 实施严格校验：

1. **受控的报告类型清单（由报告技能自己声明）**：`profile`（报告类型，下文都称报告类型）字段必须属于 `REPORT_PROFILES` 动态集合。集合由 `src/dalton/report_skills.py` 读取各报告技能 `SKILL.md` 头部声明得到：`report_profiles`（固定清单，例如 `dalton-market-digest` 声明 `market-digest-am`、`market-digest-pm`）、`report_profiles_provider`（由函数生成，例如 `dalton-bullbear-tracker` 经 `src/dalton/bullbear_tickers.py` 按 `plugins/dalton/skills/dalton-bullbear-tracker/config/*.json` 生成各 `<ticker>-tracker`）与 `helper_report_profiles`（只调用该技能共用脚本的任务，例如 `market-alert-ta-screen`）。只统计当前部署实际加载的技能：能力未开启或未随发行包发布的技能，其报告类型不在集合内。核心代码另外只提供一个通用类型 `general-card-report`（通用卡片报告，需启用 `CapabilityId.FUND_AUTOMATIONS`，且至少配置一个卡片目标）。新增报告类型时在对应技能的 `SKILL.md` 头部声明，核心代码保持不变；网页与研究总监读取的报告类型列表由后端按同一份声明提供（`GET /api/v1/dalton/report-profiles`）。
2. **结构化目标列表与通知路由前提**：必填 `profile` 与 `report_targets`（卡片目标：写成规范形式、且由报告卡片发送渠道承接的目标，Everflow 下为飞书群 `feishu:chat:oc_*` 与飞书私聊 `feishu:user:ou_*`，卡片发送由渠道插件提供）；可选 `text_targets`（纯文本长报目标）与 `failure_targets`（失败兜底告警目标），两者都接受飞书群、飞书私聊、Discord 私信 `discord:user:*`、Discord 频道 `discord:channel:*` 与个人微信私聊目标。每类目标上限均为 `MAX_PROFILE_TARGETS = 5`。报告至少要有一个输出目标：`general-card-report` 的 `report_targets` 必须非空；其他类型在 `report_targets` 与 `text_targets` 中至少有一项非空，只配置 `failure_targets` 时校验失败（`profile_invalid`）。只发纯文本的报告仍要提交 `report_targets` 字段，写成空列表 `report_targets: []`，接收对象写在 `text_targets`。
   - **填好 `metadata.report_profile` 后，还要满足属主的通知条件**：在 `submit_automation_report` 提交阶段（`_authorize_all_targets` → `src/dalton/notify/dispatch.py:evaluate_user_notify_eligibility`）还会强制校验属主的通知偏好：
     1. 属主的通知总开关 `dalton_notify_enabled`（`src/dalton/llm/model_prefs.py:resolve_dalton_notify_enabled`，**默认关闭 `False`**）必须开启，且单任务覆盖 `dalton_notify_overrides` 未将其关闭；
     2. 必须通过 `dalton_notify_routes` 路由与目标匹配检查：普通任务（未绑定有效 `report_profile`）的个人目标需在全局 `dalton_notify_targets` 中，而绑定了有效 `report_profile` 的任务其 `automation:<automation_id>` 路由中的任务级私信目标**不要求进入全局 `dalton_notify_targets` 列表**（由路由写入校验与投递前渠道身份绑定保障）；群组目标 `feishu:chat:*` / `discord:channel:*` 需属主为 `internal` / `admin` 且未撤回/解绑；
     3. 对于未命中内置分类的自定义自动化（`classification is None`），必须配置显式键 **`automation:<automation_id>`** 的路由，否则 `evaluate_user_notify_eligibility` 会直接返回 `toggle_off` 并拒绝投递。
   - **配置与排查方法**：上线新自动化前，需在设置页或用户偏好中核对属主的 `dalton_notify_enabled`、`dalton_notify_targets`、`dalton_notify_routes`（含未分类任务的 `automation:<automation_id>`）与 `dalton_notify_overrides`，并检查 `automation_report` 返回错误码（`toggle_off`、`no_authorized_target`、`target_revoked`）及 `dalton_notify_deliveries` 状态。
   - **公司任务的配置权限**：公司级任务（`scope="company"`、`user_id=COMPANY_SYSTEM_USER_ID`、`notify_storage_mode="task_row"`）与个人任务在 `report_profile` 修改上权限不同：
      - 修改非 `report_profile` 字段走 `src/dalton/services/company_agent_writes.py:update_company_agent`，允许内部成员及管理员携带 `expected_config_version` 编辑；
      - 通过 `dalton_report_delivery` 或 REST `PATCH /api/v1/automations/{id}` 修改 `metadata.report_profile` 时，因任务属主为 `COMPANY_SYSTEM_USER_ID` 而非调用者本人，普通 `internal` 成员会被拒绝（`forbidden` / `forbidden_or_not_found`，仅任务属主本人或管理员可修改）；`PUT /api/v1/dalton/automations/{name}` 禁止创建或转入 `scope="company"`（403）；
      - 公司任务采用 `notify_storage_mode="task_row"`，不写入也不读取个人 `user_preferences` 的 `automation:<id>` 路由（`execute_report_profile_rest_mutation` 与 `_sync_report_profile_in_schedule_tx` 对公司任务跳过 `sync_report_delivery_routes_in_tx`，由 `compute_route_warning_for_automation` 核对任务行级 `notify_enabled` / `notify_routes` 并按需返回 `route_warning`）；此外 `validate_report_profile_change` 在设置群目标时要求任务属主层级属于 `{"internal", "admin"}`（公司系统账号当前解析为 `company`，因此含群目标的公司任务 `report_profile` 变更目前会被 `owner_tier_forbidden` 拦截，需由任务行级配置或迁移脚本维护）。
3. **身份服务端注入与卡片载荷过滤**：`automation_report` 工具参数本身不暴露用户/任务/执行/轮次等身份字段；身份（`user_id`、`workspace_id`、`thread_id`、`run_id`、`turn_origin_automation_id`、`automation_execution_id`）完全由 `src/dalton/tools/automation_report_tools.py:_server_identity` 从服务端 `RunnableConfig.configurable` 读取，并在 `submit_automation_report` 内按 `automations` 与 `automation_executions` 表行锁核验归属。另外，提交的卡片 JSON 会由 `src/dalton/database/automation_reports.py:_FORBIDDEN_KEYS` 递归拦截接收人标识、本地路径与附件字段（`chat_id`、`open_id`、`receive_id`、`union_id`、`user_id`、`email`、`download_url`、`file_path`、`local_path`、`attachment`、`attachments`、`artifact`、`artifacts`、`images`、`path`）。

## 3. `automation_report` 工具与内容限制

智能体在执行周期报告任务末尾，调用专属工具 `automation_report`（`src/dalton/tools/automation_report_tools.py`）提交结构化交付物，支持三类结局：

- **无新增变化静默结束**：素材参数属于 `QUIET_MATERIALS`（`no`、`no_change`、`no-change`），不发出打扰消息。
- **富文本卡片批次**：拆分后单批最多 **`MAX_CARDS = 20`** 张卡片，且整批卡片序列化 JSON 合计不超过 **`MAX_CARD_JSON_BYTES = 262144`**（256 KiB）。
- **Markdown 纯文本长报**：最长 **`MAX_TEXT_CHARS = 40000`** 字符，适合周报/长摘要在群聊或私聊直接可读展开。

提交前，`submit` 会按“先锁 `automations` 行、再锁 `automation_executions` 行”的固定锁序获取行锁，在同一个事务内复用用户偏好与团队分级检查；即便自动化因转入后台续跑而跨越了原始轮次上下文，通过执行行归属校验后仍可完成合法报告提交。

## 4. 投递渠道、执行历史投递状态与失败告警机制

- **投递执行（`src/dalton/notify/dispatch.py`）**：经由 `dalton_notify_deliveries` 台账统一调度，并调用宿主机 `dalton-channel-gateway`（`127.0.0.1:8962`）投递至飞书群、飞书私聊、Discord 频道或 Discord 私信（超大飞书卡片自动拆分投递）。投递前再次核查通知总开关、目标未撤回与用户路由权限；向管理员发送配置异常提醒时由 `dalton_report_delivery_admin_notices`（迁移 `d040`）节流去重。
- **执行历史投递状态聚合（`src/dalton/services/execution_delivery_status.py`）**：查询自动化执行列表、详情与系统任务摘要时，保持执行本身的状态（`completed` / `succeeded`）不变，同时基于 `dalton_notify_deliveries` 与 `delivery_result` 动态聚合 `delivery_summary`，区分全部送达（`delivered`）、重试中/待确认（`retrying` / 未确认）、部分目标失败（`partial_failed`）与全部失败（`failed`），并附带各目标中文原因。
- **确定性失败告警（`automation_report_failure_alert`）**：
  - 当已落库的卡片批次在重试耗尽后达到确定性终端失败状态时（`src/dalton/database/automation_reports.py:card_delivery_is_terminal` 判定：`attempts_exhausted` 或 `status="failed"` 且尝试次数 ≥ 上限，同时排除 `UNCERTAIN_NOTIFY_ERROR_CODES` 等不确定中间态或开关关闭跳过类错误），系统会依据提交时**冻结在原批载荷中的 `failure_target_snapshot`** 插入一条独立补充告警行（`source = FAILURE_ALERT_SOURCE`，正文长度上限 **`MAX_FAILURE_TEXT_CHARS = 2000`**）。
  - 插入告警前会回查原生发送子台账：若实际上卡片已成功发出或尚有未决状态（`in_flight` / `unknown` / `partial` / `gateway_restarted`），则清除陈旧外层失败并取消误发告警。
