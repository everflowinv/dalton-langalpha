# 无人值守回合的现金模型保底设计文档（第 2 版：极简复用方案）

> 状态：已上线（2026-12-02 改为通用选模：按配置列表 → 有效备用链按量模型 → 目录按量模型顺序选取第一个可用按量 API 模型；遵循「流程灵活、只做最小改动、零新建表」原则）
> 适用形态：Everflow 生产形态（`DALTON_PROFILE=everflow`）与独立核心安装形态（`DALTON_PROFILE=core`）

## 0. 结论与推荐方案

当定时任务、唤醒、通知轮及其子智能体遇到主订阅模型不可用，且白名单内的全部 `$0` 订阅模型均处于冷却或授权失效状态时，系统直接复用现有的运行级预算预留与结算链路，按通用选模规则切到**第一个可用的按量计费 API 模型**完成回合：

1. **直接复用现有预留与防重扣账本（零新建表）**：完整复用 `LocalBudgetPort`（`src/dalton/budget/port.py:56-305`）、`dalton_budget_reservations`（`src/dalton/migrations/versions/d001_budget.py:42-69`）与回合生命周期单次结算（`src/server/database/runs/lifecycle.py:754-989`）。仅在 Dalton Alembic（数据库结构迁移工具）迁移 `d066` 中给现有两张表各补 **1 列**：配置表加 `unattended_cash_daily_cap_usd`，预留表加 `is_unattended_fallback`，并在切向选定的按量模型时把首次租约预留提前到模型调用前同步执行。
2. **只设一个上限**：每个归属主体仅设一个**「现金保底每日上限」**——个人用户默认 **`$2.00` / 日**，公司系统主体 `system:dalton-company`（`src/dalton/company_identity.py:18`）默认 **`$10.00` / 日**。当日用满即停止启用现金模型，交由批次 105 失败通知回执（`src/dalton/notify/failure_receipts.py:1458-1595`）告知归属人。
3. **每日最多 1 次提醒 + 摘要标花费**：直接利用现有渠道投递表 `dalton_channel_deliveries.delivery_key` 主键去重（`src/dalton/migrations/versions/d030_channel_gateway.py:202`），按「主体 + 自然日」每天最多给主管理员发 1 条私信提醒；任务结果摘要首行注明本次选定按量模型的显示名及美元花费。
4. **范围聚焦运行级回合**：覆盖定时任务首轮、续跑/通知轮、独立唤醒及其子智能体；网页与飞书/微信/Discord 人工对话保持原状；宿主机单次辅助调用（`assist_json`、`/internal/llm/complete`）建议保持纯 `$0` 订阅池，省去非运行级账本改造。
5. **一个总开关**：新增 `DALTON_UNATTENDED_CASH_FALLBACK_ENABLED`，Everflow 与核心安装默认均为 `false`。

---

## 1. 触发条件与适用范围

1. **「所有 `$0` 订阅都冷却」的判定（与批次 104 完全同源）**：
   - 复用 `inspect_subscription_availability`（`src/dalton/llm/unattended_fallback.py:448-644`）与 `is_quota_or_auth_switch_trigger`（`:780-831`）。当原定 OAuth（开放授权协议）订阅主模型命中配额终态耗尽（Redis 内存缓存冷却键属于 `QUOTA_OR_AUTH_REASONS`，`:44-52`）或授权终态失效（`needs_reauth` / `disconnected`，`src/server/services/llm/availability.py:216-264`），且管理员白名单 `internal_llm.allowed_models`（`src/dalton/dalton.yaml:161-165`）为空或池内全部候选均处于冷却/授权失效时，触发通用按量现金保底选模。瞬时 `429 rate_limited`（短时限流）仍在原模型上退避重试（`:610-621`）。
2. **回合范围与现有换模机制对齐**：
   - **纳入**：定时任务首轮、归属执行的续跑轮/通知轮（`src/dalton/services/automation_thread_model.py:1650-1790`）、独立唤醒回合（`src/server/services/wakeups/delivery.py:210-330`），以及无人值守回合派发的子智能体（`src/dalton/llm/subagent_quota_fallback.py:110-185`，同步将 `:30-36` 原因集对齐 `QUOTA_OR_AUTH_REASONS`）。开关开启后统一取代 `src/dalton/services/automation_subscription_fallback.py:246-318` 的旧尾项回退链。
   - **保持原状**：人工网页对话与渠道单轮换模（`ChannelTurnQuotaFallbackController`，`src/dalton/llm/unattended_fallback.py:1350-1600`）只用 `$0` 订阅池。
   - **建议排除内部单次调用（`assist_json`、`/internal/llm/complete`）**：这两处仅写单次日志表 `dalton_llm_journal`（`src/dalton/database/llm_journal.py:42-68`），独立于 `conversation_responses` 运行记录。保持它们仅使用 `$0` 订阅池（全冷却时按原逻辑降级或报错），整套现金保底即可完全复用现有运行级预留表。

---

## 2. 复用现有额度预留结算机制与最小补齐

### 2.1 现有机制已具备的能力（直接复用）

1. **运行级预留与主子共享租约**：`build_run_credit_gate`（`src/server/services/credit_gate_port.py:432-434`）在本地预算模式下绑定 `LocalBudgetPort`（`src/dalton/budget/port.py:56-305`），以 `run_id`（UUID，通用唯一识别码）为唯一键写入 `dalton_budget_reservations`（按默认 `$1.00` 租约块预留，`src/dalton/dalton.yaml:93`）。子智能体通过 `spawn_child`（`src/ptc_agent/agent/middleware/credit_gate.py:478-505`）共享父回合租约，在途花费通过 `credit_ledger.heartbeat`（`src/server/database/runs/credit_ledger.py:47-76`）单调递增刷新。
2. **并发串行与防重复扣费已闭环**：
   - **并发锁**：同一 `(user_id, budget_day)` 的预留与对账统一由 PostgreSQL（关系型数据库）事务咨询锁 `acquire_budget_advisory_lock`（`src/dalton/database/budget.py:29-34`）串行保护；
   - **防重复提交**：`start_run`（`src/server/database/runs/lifecycle.py:376-408,708-711`）由唯一索引 `uq_responses_request_key` 拦截重传的自动化/唤醒/通知请求，确保同一事件只跑一次模型；
   - **单次结算、崩溃过期与迟到回执补差**：`finalize_run`（`src/server/database/runs/lifecycle.py:754-989`）在单次原子事务内写入 `conversation_usages` 并标记 `usage_settled_at`，子智能体由 `settle_task_run` 与 30 分钟超时清扫 `settle_abandoned`（`src/server/database/runs/credit_ledger.py:78-112,174-319`）封口；`reconcile_reservations_sql`（`src/dalton/database/budget.py:495-804`）用 `dalton_cash_usd`（`src/dalton/migrations/versions/d007_llm_call_journal.py:17-35`，自动统计非 OAuth 的按量 Token 分词费用）按实际花费结算并释放差额、对进程崩溃过期的租约转 `expired` 保守记账（`:715-745`）、对迟到的子智能体账单按 `GREATEST` 补差（`:775-803`），且 `fetch_unreserved_usage_today`（`:928-931`）排除已有预留行，天然防重扣。
   - **主体归属**：个人任务 `user_id` 为属主本人；公司级定时任务已由数据库检查约束固定 `user_id = 'system:dalton-company'`（`src/dalton/migrations/versions/d035_company_automations.py:266`），自动落入公司主体账本。

### 2.2 为什么现有机制还差一步，以及最小改动（迁移 `d066` 仅加 2 列）

- **仅有的两处缺口**：
  1. `dalton_budget_config.daily_cap_usd`（默认 `$100`，`src/dalton/dalton.yaml:91`）是含人工付费研究在内的账户总日额度，缺少独立的「无人值守现金保底每日小额上限」，且预留行未区分是否为无人值守保底触发；
  2. 现有入口 `enforce_local_admission`（`src/dalton/budget/gate.py:77-142`）只读余额、等流启动后才异步首次调用 `acquire`（`src/server/services/credit_gate_port.py:423-426`），整点并发触发多个无人值守任务时会同时看到未扣减余额。
- **最小补法（`src/dalton/migrations/versions/d066_unattended_cash_fallback.py`，`down_revision = "d065"`）**：
  ```sql
  ALTER TABLE dalton_budget_config
      ADD COLUMN unattended_cash_daily_cap_usd NUMERIC(12, 6) NULL CHECK (unattended_cash_daily_cap_usd >= 0);
  ALTER TABLE dalton_budget_reservations
      ADD COLUMN is_unattended_fallback BOOLEAN NOT NULL DEFAULT FALSE;
  ```
  - **派发前同步预留**：当无人值守主回合（或中途派发的子智能体）切向选定的按量模型时，在首次调模型前同步调用 `LOCAL_PORT.acquire(subject_id, run_id, ..., is_unattended_fallback=True)`。在同一个 `acquire_budget_advisory_lock` 锁内汇总当日 `is_unattended_fallback = TRUE` 的 `charge_usd`，同时校验「现金保底每日上限」与「总日预算」并直接写入 `open` 预留行（授予额取 `min(reserve_chunk_usd, 保底日剩余, 总日剩余)`）。
  - **超限干净结束**：准入不足返回 `429 dalton_daily_budget`；若运行中途续租触顶，对 `is_unattended_fallback` 回合直接抛 `CreditStopError` 终止（复用子智能体路径 `src/ptc_agent/agent/middleware/credit_gate.py:691-693`，避免 `interrupt()` 把唤醒线程留在待人工确认态），统一触发 105 失败回执。

---

## 3. 每日上限、现金模型与提醒通知

1. **单一每日上限与设置入口**：
   - 默认值写在 `src/dalton/dalton.yaml`：个人用户默认 **`$2.00` / 日**，公司主体 `system:dalton-company` 默认 **`$10.00` / 日**（`unattended_cash_daily_cap_usd` 为 `NULL` 时取默认，设为 `0` 即停用该主体保底；时区沿用主体预算时区 `Asia/Shanghai`，`src/dalton/dalton.yaml:3,96`）。
   - 设置位置：在网页「设置 → 用量与预算」（`web/src/pages/Settings/panels/dalton/DaltonBudgetCard.tsx:42-463` 与 `src/dalton/app/router.py:811-868`）增加「无人值守现金保底日上限」输入框（管理员额外可改公司主体值）；Chief of Staff（研究总监，跨工作区全局助手）读写该字段直接调用同一预算接口即时生效。
2. **通用选模规则、价格与失败处理**：
   - **候选顺序**（`src/dalton/llm/unattended_cash_fallback.py:resolve_cash_fallback_candidates`）：
     1. 当配置 `autonomy.unattended_cash_fallback_models`（`src/dalton/dalton.yaml` / `src/dalton/dalton.core.yaml`，默认 `[]`）非空时，按配置列表顺序选模；
     2. 当配置列表为空时，先取回合属主有效备用链（已保存的 `fallback_models`，未保存时取部署默认 `llm.fallback`）里的按量模型（保持原顺序），再接模型目录里其余可见按量模型（按目录顺序）。
   - **按量判定与可用条件**：通过 `resolve_model_billing`（`src/dalton/services/team_model_catalog/billing.py`）识别按量模型；按顺序取第一个同时满足「提供方未在 `models.disabled_providers` 禁用、组织策略放行、属主按同付费人规则有可用 BYOK 或部署级密钥、当前无 Redis 冷却记录（复用 `build_quota_cooldown_key`）」的模型。
   - **回合内复用与无可用模型处理**：准入时选定一次并写入 `CashFallbackAdmission.model_name`，同回合后续续租、摘要、管理员日提醒及子智能体沿用该模型（子智能体拿不到父回合选定结果时按同一规则选模）。若全部候选均不可用，返回 `status="no_credentials"`、`reason="no_cash_model_available"`，直接交给批次 105 失败回执，跳过预算预留。单价直接复用三层模型目录快照与 `src/llms/manifest/providers.json`（由 `dalton_cash_usd` 结算）；选定模型调用失败时通过 `release_reservation`（`src/dalton/database/budget.py:171-190`）释放未发包预留。
3. **主管理员提醒（每主体每天最多 1 次）与结果摘要**：
   - **每日提醒**：当某主体当日首次成功预留并启用选定按量模型时，向主管理员（`get_primary_admin_user_id`，`src/dalton/access_tiers.py:330-358`）已绑定的私聊渠道（飞书/微信/Discord）入队 1 条通知，固定 `delivery_key = f"notice:ucash_daily:{budget_day}:{subject_id}"`（利用 `dalton_channel_deliveries` 主键天然去重，同主体同日后续触发自动忽略）。
   - **提醒文案示例**：`【现金保底提醒】全部 $0 订阅冷却中，公司定时任务（美股盘前异动扫描）今日已启用按量模型 <选定模型显示名>（今日保底上限 $10.00）。该主体今日仅提醒此 1 次。`
   - **任务结果摘要首行**：结算时（`src/server/services/automation_settlement.py:1158-1161`）调用现有 `get_run_actual_cash_usd`（`src/dalton/budget/service.py:772-840`）汇总本次执行的现金花费，在摘录和推送正文首行注明：`（注：订阅模型均在冷却，本次由按量模型 <选定模型显示名> 完成，花费 $0.06）`。

---

## 4. 总开关、核心安装行为与开开关前必修项

1. **总开关与开启顺序**：新增一个总开关 `DALTON_UNATTENDED_CASH_FALLBACK_ENABLED`（`src/dalton/settings.py`，默认 `false`）。无人值守 `$0` 订阅额度降级（104）不再设独立开关，`$0` 订阅白名单（`internal_llm.allowed_models`）非空即启用（核心安装默认白名单为空，不启用）。上线顺序：修完下述必修项 → 开 `DALTON_FAILURE_NOTICE_ENABLED=1`（105）观察 24h → 确认 `$0` 订阅白名单非空观察 24h → 部署 `d066` 并开现金保底开关。
2. **独立核心安装（`DALTON_PROFILE=core`）**：形态只用 `src.dalton.profile` 判断，能力只用 `src.dalton.capabilities` 判断（`docs/dalton/features/standalone-core.md:1-163`）。`src/dalton/dalton.core.yaml` 默认关闭本开关且 `unattended_cash_fallback_models: []`；若管理员手动开启，系统自动从属主有效备用链与模型目录里选取第一个已配 BYOK 或部署级密钥的可用按量模型（支持任意已配置厂商），全部候选均无可用凭据或处于冷却时在预留前直接跳过现金保底并保留原模型错误；未启用 `CapabilityId.CHANNEL_GATEWAY`（`src/dalton/capabilities.py:105`）时跳过渠道提醒外呼。
3. **开开关前遗留项核查（仅保留真会丢通知/多扣钱的项）**：
   - **已随批次 136 合入主分支（`156cf9613`）修完**：`automation_executor.py:1579-1604` 结算前先写 `pending_settlement`、`automation_thread_model.py:1700-1709` 唤醒默认模型冷却探测、`channel_gateway.py:19419-19424` 租约世代复查、`automation_subscription_fallback.py:928-984` 摘要前缀去重、`agent-routes.ts:208-236` 启动周期清扫。
   - **开开关前唯一必修项**：`src/dalton/database/channel_gateway.py:19050-19053` 查询 `status = 'finishing'` 缺少时间窗口限制，网关每 30 秒清扫（`integrations/dalton-channel-gateway/src/agent-routes.ts:414-460`）会扫到刚进入收尾的正常任务并以 `isRecovery: true`（`:1487,2034`）将在途通知判败封口，造成通知静默丢失。**修法**：数据库查询语句（SQL）加 `AND updated_at < NOW() - INTERVAL '2 minutes'`，并将 `agent-routes.ts:1135` 的执行 ID 统一转小写加锁。
   - **其余审查项**（`failure_receipts.py:478` 双重崩溃窗口删本地缓冲文件、`server.ts:859` 纯 `outgoing` 模式、`internal_llm_router.py` / `complete.py` 单次日志边界等）：均属于极端边角且在排除内部单次现金回退后零多扣费风险，**暂缓，记入排期**。

---

## 5. 测试计划、分步实施与待拍板问题

- **测试重点**（真实 PostgreSQL 测试库，替身用 `create_autospec`）：① 10 并发调用同步 `LOCAL_PORT.acquire(..., is_unattended_fallback=True)` 验证总锁定额严格 `<= unattended_cash_daily_cap_usd`；② 进程中断与恢复结算验证 `reconcile_reservations_sql` 只扣一次；③ 验证同一 `(budget_day, subject_id)` 的管理员提醒 `delivery_key` 仅投递 1 次。
- **两步实施**：
  1. **步骤 1（开 105，确认 104 生效）**：修 `channel_gateway.py:19051` 的 2 分钟过滤与 `agent-routes.ts:1135` 小写锁，打开 105 开关（回退：`DALTON_FAILURE_NOTICE_ENABLED` 拨回 `0`）；104 随 `$0` 订阅白名单非空自动生效，要停用时清空白名单。
  2. **步骤 2（上线现金保底）**：合入 `d066` 两列迁移、`port.py/service.py` 保底日上限核算、派发前同步 `acquire`、管理员日提醒与花费摘要、`DaltonBudgetCard.tsx` 输入框，验证后打开 `DALTON_UNATTENDED_CASH_FALLBACK_ENABLED=1`（回退：开关拨回 `0`，两列向后兼容保留）。
- **待用户决定的问题（最多 3 项）**：
  1. **每日保底上限默认值**：推荐 **个人 `$2.00` / 日、公司 `$10.00` / 日**（备选：个人 `$1.00` / 日、公司 `$5.00` / 日）。
  2. **宿主机单次调用（`assist_json`、`/internal/llm/complete`）**：推荐 **保持仅用 `$0` 订阅池、暂不纳入现金保底**，零额外账本改动（备选：后续有实际痛点再单独接入）。
  3. **公司定时任务群推送摘要**：推荐 **首行直接写明模型与美元花费（如 `$0.06`）**（备选：群消息只写模型名，金额仅见网页记录与管理员提醒）。
