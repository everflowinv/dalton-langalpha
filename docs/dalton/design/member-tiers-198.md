# Lane 198 设计：成员分档在网页端设置（内部 / 外部 / 管理员）

## 1. 现状（文件:行号）

当前成员分档在两种安装形态下分叉成两套数据源，且均无网页端改档入口：

- **Everflow（`DALTON_AUTH_MODE=supabase`）**：分档由环境变量实时计算——先判 `system:dalton-company` 为 `'company'`、单人 `oss` 为 `'admin'`，再判 `user_id ∈ DALTON_PM_USER_IDS` 为 `'admin'`，`users.email.strip().lower() ∈ DALTON_ALLOWED_EMAILS` 为 `'internal'`，其余（含 `dalton_members` 受邀成员及不在任何名单的 `users` 行）一律为 `'external'`（`src/dalton/access_tiers.py:590-638`）。属主分类 `classify_owner_tier` 对有非空邮箱的 `users` 行返回 `'admin' | 'internal' | 'external'`，查库报错、无 `users` 行或邮箱为空时返回 `'unknown'`（`src/dalton/access_tiers.py:661-721`）。渠道与 MCP 成员存活检查 `check_team_member_status_live` 校验 `DALTON_ALLOWED_EMAILS ∪ dalton_members`，不在其中返回 `'removed'`（`src/dalton/access_tiers.py:449-529`、`src/dalton/mcp_gateway/oauth.py:1676-1694,1784`、`pats.py:296`）。团队凭据持有人与首位管理员固定返回 `DALTON_PM_USER_IDS[0]`，不要求该 ID 已存在 `users` 行（`src/dalton/credentials.py:138-143,266-270`；`src/dalton/access_tiers.py:330-331,360-361,397-398`）。
- **独立安装（`DALTON_AUTH_MODE=local`）**：迁移 `d047` 已建 `dalton_user_roles(user_id, tier)` 与 `dalton_credential_holder(singleton_id, holder_user_id)`（`src/dalton/migrations/versions/d047_local_auth_and_roles.py:49-70`），`d048` 已扩展 `dalton_invites.tier` 为 `('admin', 'internal', 'external')`（`src/dalton/migrations/versions/d048_invite_admin_tier.py:30-35`），但改档仅能走服务器 CLI `reset-password --grant-admin`（`src/dalton/auth/cli.py:210`、`src/dalton/auth/roles.py:130-197`）。
- **新成员加入与会话轮次现状**：
  1. **登录白名单与首登建号**：Supabase JWT 在 `src/dalton/auth/__init__.py:604-628` 调 `is_team_member(email)` 校验 `DALTON_ALLOWED_EMAILS ∪ dalton_members`（`src/dalton/invites.py:152-204`），再由 `POST /api/v1/auth/sync`（`src/server/app/users.py:157-248`、`src/server/database/user.py:209-260`）写入 `users`。
  2. **单次邀请**：`local` 模式单事务写 `users`、`dalton_local_credentials`、`dalton_user_roles` 与 `dalton_members`（`src/dalton/invites.py:792-977`）；`supabase` 模式把邀请档位写死为 `'external'`（`src/dalton/invites.py:502-505`），兑换时经 Supabase Admin API 拿到 `supabase_user_id`（`:1075`），但只写 `dalton_members` 与 `dalton_invites`（`:1077-1117`），未写 `users` 与 `dalton_user_roles`。
  3. **运行中对话令牌缓存**：轮次启动时 `src/server/handlers/chat/ptc_run.py:1506-1510,1533-1534` 将 `_turn_caller_tier` 固化进 `configurable["caller_tier"]`；`ExecuteCode`（`src/ptc_agent/agent/tools/code_execution.py:225,275-290`）与 `Bash`（`src/ptc_agent/agent/tools/bash.py:383`）在每次工具调用入口经 `src/dalton/sandbox_caller_identity.py:151-158,339-340,370-392` 优先读该轮次静态字段并由 `src/ptc_agent/core/sandbox/execution.py:318-321`（及自动补包重试 `:737`）签发沙箱命令环境变量 `DALTON_CALLER_TOKEN`（`mcp_client_runtime.py:2260,2279`）；直接研究客户端走 `src/dalton/mcp_gateway/research_client.py:350-356` 逐请求读档签名；研究主机 `src/dalton/research_host/app.py:1361,1388` 按令牌内 `tier` 放行。
- **环境变量直读、间接读取、文案与脚本全量清单**：
  - 配置与核心入口：`src/dalton/settings.py:454-455,500-516,608-616,1052-1056`、`src/dalton/access_tiers.py:68-72,176-529,565-773`、`src/dalton/credentials.py:118-305,335-386`、`src/dalton/deployment_credentials/auth.py:110-128`、`src/dalton/deployment_credentials/feishu_migration.py:80-106,141-199`（被历史迁移 `d068_feishu_vault_migration.py:52` 调用）、`src/dalton/auth/__init__.py:571-624,948-971`、`src/dalton/invites.py:121-216,339-340,490-518,1036`。
  - 业务旁路：`src/dalton/sharing.py:122-175,903-967,1139-1203,2721-2834,2932-3040`、`src/dalton/coverage/dedup.py:541-564`、`src/dalton/coverage/locked_recheck.py:419-474`、`src/dalton/database/company_automations.py:647-711`、`src/dalton/monitors/db.py:890-916`、`src/dalton/data_jobs/scheduler.py:242-258,708,922-929,975-984,1120-1123,1247-1260,3955-3976,4984-4991`、`src/dalton/services/model_availability_watch.py:79-97`、`src/dalton/conversations/render.py:1213-1223`、`src/dalton/data_map/health.py:1764-1768`、`src/dalton/services/openclaw_admin.py:275-279`。
  - 报错文案与运维脚本：`src/dalton/app/router.py:2522`、`src/dalton/app/internal_llm_router.py:200`、`src/dalton/autonomy/system_jobs.py:1852,2773,3277`；`scripts/dalton/bridge_subprocess_env.py:252,781`、`scripts/dalton/realrun/check_env.py:192-195`、`scripts/dalton/realrun/_common.py:810-812`、`scripts/dalton/ops/probe_workspace_dedup.py:74-76`。
- **网页端与迁移链现状**：
  - 设置「成员」面板 `web/src/pages/Settings/panels/dalton/DaltonTeamMembersPanel.tsx:6-15` 仅含 `DaltonInvitesCard` 与 `FeishuReadScopesCard`。
  - Dalton 迁移链当前最大编号经核实为 `d072`（`src/dalton/migrations/versions/d072_add_dalton_mcp_pats.py:15`），下一编号为 **`d073`**。

---

## 2. 数据模型

### 2.1 复用 Dalton 自有表 + 增量迁移 `d073`（不改上游 `users` 表）

全形态统一复用 `d047` 已建的 **`dalton_user_roles(user_id, tier, granted_by, created_at, updated_at)`** 与 **`dalton_credential_holder(singleton_id, holder_user_id, updated_by, updated_at)`**。新增迁移 **`d073_member_tier_import_and_audit.py`**（`down_revision = "d072"`，纯增量 Expand-only）：

1. **`dalton_roster_import_state`**（首次导入封存状态单行表）：
   - `singleton_id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (singleton_id = 1)`
   - `roles_sealed BOOLEAN NOT NULL DEFAULT FALSE`（Step 1 保持 `FALSE`，Step 2 最终导入完成后置 `TRUE`）
   - `holder_sealed BOOLEAN NOT NULL DEFAULT FALSE`（仅当 `DALTON_PM_USER_IDS[0]` 已写入 `dalton_credential_holder` 时置 `TRUE`）
   - `imported_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`
2. **`dalton_roster_pending`**（白名单未首登邮箱专用暂存表，与旧版在线准入表 `dalton_members` 彻底隔离，回滚安全）：
   - `email_norm TEXT PRIMARY KEY CHECK (email_norm = LOWER(BTRIM(email_norm)) AND email_norm <> '')`
   - `initial_tier TEXT NOT NULL DEFAULT 'internal' CHECK (initial_tier IN ('internal', 'external'))`（**禁止存 `'admin'`**，杜绝按邮箱授予管理员）
   - `updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`
3. **`dalton_pending_roles_by_uuid`**（按 UUID 绑定的待落库角色专用表，覆盖未首登 PM 与 Supabase 已兑换邀请，避免兑换时预建 `users` 行）：
   - `user_id TEXT PRIMARY KEY`、`tier TEXT NOT NULL CHECK (tier IN ('admin', 'internal', 'external'))`、`source TEXT NOT NULL CHECK (source IN ('pending_pm', 'invite_redeem'))`、`granted_by TEXT NULL`、`created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`、`updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`，建索引 `(source)`。
4. **`dalton_user_role_audit`**（只追加审计表，附与 `d063:77-101` 同构的 `BEFORE UPDATE OR DELETE OR TRUNCATE` 防篡改触发器）：
   - `audit_id BIGSERIAL PRIMARY KEY`、`target_user_id TEXT NOT NULL`、`actor_user_id TEXT NOT NULL`、`action TEXT NOT NULL CHECK (action IN ('env_import', 'bootstrap', 'invite_redeem', 'member_seed', 'set_tier', 'remove_member', 'cli_grant'))`、`previous_tier TEXT NULL`、`new_tier TEXT NULL`、`client_ip TEXT NULL`、`created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`，建索引 `(target_user_id, created_at DESC)`。

### 2.2 取值与跨模块一致性

- **存储取值**：`dalton_user_roles.tier` 仅存 **`admin`**、**`internal`**、**`external`** 三档（只给团队名册内成员写行；名单外账号无角色行）。`system:dalton-company` 在查库前返回运行期 `'company'`；属主查库异常或无有效邮箱用户返回运行期 `'unknown'`。
- **跨模块零转换一致**：MCP 网关（`src/dalton/mcp_gateway/{server.py:134,pats.py:304,oauth.py:2527,agent_tools.py:823,guards.py:146-147}`）、研究数据源访问规则 197（`sandbox_caller_identity.py:132-148`、`research_host/auth.py:46-49`）、工作区与链接分享 191（`sharing.py`、`share_links.py:69-82`、`share_access.py:150-185`、`threads/sharing.py:65-100`、`share_audience.py:148-151`）均使用同一套三档值。自选股监控档位 `core / watch / radar`（`coverage/service.py:840`）与成员权限分档正交。

---

## 3. 读取与缓存

### 3.1 多进程缓存与时间戳栅栏（防并发在途读回填旧档）

`src/dalton/access_tiers.py` 采用**“进程内 5 秒正向缓存 + Redis Pub/Sub 失效广播 + 失效单调时间戳栅栏”**：

1. **缓存与旁路**：`_role_cache: dict[str, tuple[RoleTier, float]]` 仅缓存命中的 `'admin' | 'internal' | 'external'`（TTL = `5.0s`），不缓存缺行与异常；凡 `conn is not None` 或事务加锁路径（`roles.py:155`、`credentials.py:211`、`monitors/db.py:904`）一律绕过缓存直读 PostgreSQL。
2. **时间戳栅栏**：维护 `_invalidated_at: dict[str, float]` 与 `_global_invalidated_at: float`（`time.monotonic()`，定期清理超过 60s 的键）。本进程写提交或经 `get_shared_pubsub_client()`（`workspace_status_pubsub.py:100`）收到 Redis `dalton:user_roles:changed` 通知时，删除 `_role_cache[uid]` 并记 `_invalidated_at[uid] = time.monotonic()`。查库前记 `read_started_at = time.monotonic()`，返回后仅当 `read_started_at > max(_global_invalidated_at, _invalidated_at.get(uid, 0.0))` 时才以 `read_started_at + 5.0` 写回缓存——失效前启动的在途旧读绝不回填，常态 `< 100ms` 生效，最长 `≤ 5s`。

### 3.2 缺行语义、冷启动容错与任务密钥守卫

1. **无角色行账号严格保持今天的结果**：
   - **调用方分档（`get_user_tier`、`is_internal_or_admin`）**：无角色行或查库异常均返回 **`'external'`** / `False`。
   - **属主分类（`classify_owner_tier`、`classify_owner_tier_sync`、`classify_owner_tiers_batch`）**：单次联表 `SELECT u.user_id, LOWER(BTRIM(COALESCE(u.email, ''))) AS email, r.tier FROM users u LEFT JOIN dalton_user_roles r ON r.user_id = u.user_id`——有角色行返回 `r.tier`；**无角色行时，邮箱非空返回 `'external'`，无 `users` 行或邮箱为空返回 `'unknown'`**；查库异常返回 `'unknown'`。
   - **渠道与 MCP OAuth/PAT 名册存活检查（`check_team_member_status_live`）**：有 `dalton_user_roles` 行或 `users.email`（`LOWER(BTRIM(...))`）命中预置 `dalton_members` 行返回 `'active'`；**无角色行且不在 `dalton_members` 中返回 `'removed'`**；查库异常返回 `'lookup_error'`。`src/dalton/mcp_gateway/oauth.py:1676-1694,1784`（`_check_member_active` / `verify_mcp_grant_active`）与 `pats.py:296` 直接复用该函数，名单外账号的旧授权在重验时与今天一致返回 `member_removed`（异常转 `503`）。单人免密 `oss` 模式维持 `'admin'` / `'active'`。
2. **持有人与主管理员（LKG + 冷启动区分依赖请求与状态展示）**：
   - `credentials.get_team_credential_holder_id(_async)` 与 `access_tiers.get_primary_admin_user_id(_sync/_strict)` 在进程内各自保留 `_last_good: tuple[bool, str | None]`（每次成功查库更新，变更广播仅触发重读不清空 LKG）。查库失败且已有 LKG 时，打告警并返回最近一次成功值。
   - **新 worker 冷启动首次读失败且尚无 LKG 时**（当 `holder_sealed=FALSE` 时仍按今天直读 `DALTON_PM_USER_IDS[0]`；当已封存或 `local` 模式查库失败时）：
     - **依赖团队凭据的请求**（模型调用、OAuth 令牌读写、密钥配置、`/api/v1/dalton/credentials/status`）：返回 HTTP **`503`**；`get_primary_admin_user_id(_sync)` 返回 `None`，`_strict` 原样上抛异常。
     - **`/users/me` 等仅展示状态的资料读取**（`src/server/app/users.py:293`、`src/server/database/user.py:337,952`）：调用非抛错 `try_resolve_credential_holder_id(user_id)`，冷启动失败时不中断请求，按本人 `user_id` 查回资料并在 `UserResponse`（`src/server/models/user.py:367`）置 `credential_status_unavailable = True`，前端将团队凭据状态展示为「暂时无法确认」（`useSetupGate.ts:50` 对该未确认态不跳设置向导），整个 `/users/me` 正常返回 `200`。
   - 团队凭据/目录的**管理员写权限守卫**（`resolve_credential_write_holder`、`is_catalog_admin(_async)`、`is_credential_admin`）仍实时查库闭锁。
3. **数据任务密钥（认领前全量核验 `required_secrets`，覆盖 `container` 与 `host`）**：
   - `src/dalton/data_jobs/scheduler.py`：在 `claim_next_queued_run`（`:708`）进入占槽事务之前——即占槽 `UPDATE dalton_data_task_slot`（**`:922-929`**）与状态由 `queued` 转 `starting` 的 `UPDATE dalton_data_task_runs`（**`:975-984`**）之前，且位于 `if runner == "container":` 低内存块（`:868-901`）之外，对 **`container` 和 `host` 两类任务统一执行**：
   - 若候选任务声明的 `required_secrets` 非空，先调用 `resolve_task_vault_secrets(required_secrets)`（`:242-258`）。该函数通过返回类型/专用异常明确区分两类未就绪状态：**① 拿不到主管理员或查库异常**（调 `get_primary_admin_user_id_strict` 失败/返回 `None` 或解密查询报错，抛 `TaskSecretsUnavailableError(reason="primary_admin_unavailable" | "vault_query_failed")`）与 **② 声明的密钥不全**（查询成功但 `required_secrets` 中存在任一缺失或空值键，记录缺失键名）。两种情况均打结构化告警并使任务保持 **`status = 'queued'`**、槽位保持 `idle`，留待后续轮询重试，绝不带空密钥或残缺密钥进入 `:1120`（container）或 `:1247, :3960`（host）启动任务。
4. **公司自动化快照解析**：`src/dalton/database/company_automations.py:647-711` 的 `resolve_owner_tier_for_snapshot` 在传入连接 `conn` 上查 `users LEFT JOIN dalton_user_roles`（无角色行且非系统账号返回 `'external'`），**数据库查询失败原样上抛**，绝不记成 `'external'`。

### 3.3 运行中对话在「下一次工具调用」时生效

- `src/dalton/sandbox_caller_identity.py:151-158`（`resolve_caller_tier_from_config`）：当 `cfg.get("user_id")` 非空时始终调 `await resolve_caller_tier(user_id)`（走 5s 栅栏缓存），同时删除 `src/server/handlers/chat/ptc_run.py:1506-1510,1533-1534` 的轮次级 `_turn_caller_tier` 冻结。运行中的对话在成员改档后，下一次 `ExecuteCode`（`code_execution.py:225`）、`Bash`（`bash.py:383`）或直接研究调用（`research_client.py:350`）即在 `≤ 5s` 内签发新档位令牌（单次 `ExecuteCode` 内部子进程边界见 §9）。

---

## 4. 首次导入与分步封存

### 4.1 启动顺序与非阻断检查

1. `src/server/app/setup.py:441`（连接池打开前）：`log_dalton_auth_startup_if_enabled` 仅校验 `SUPABASE_URL`、`/auth/v1/settings` 与 `INTERNAL_SERVICE_TOKEN`，不查数据库，移除原 `:948-965` 的环境变量名单报错。
2. `setup.py:473/479` 打开数据库连接池后，`setup.py:498` `run_auth_db_startup_hook`（`src/dalton/auth/bootstrap.py:154`）执行导入（设 `SET LOCAL lock_timeout = '5s'` 有界等待），并检查 `dalton_user_roles` 中 `tier = 'admin'` 行数：若 `< 1`，**只打 `logger.warning` 告警日志，绝不阻止启动**。
3. Step 1 的影子比对完全移出请求路径，改由 `setup.py` lifespan 启动的后台批量任务（`src/dalton/auth/tier_shadow.py`）在启动后跑一次、之后每 30 分钟跑一次：使用独立短连接（不复用业务连接池与业务事务）、显式设置 `READ ONLY` 与 `statement_timeout`，对 `users` 全量逐人比对分档、属主分类、成员存活（白名单外 PM 对齐今天按 `'removed'` 比）以及持有人/主管理员（`PM[0]` 未首登时跳过不比），不一致打 `[TIER_SHADOW_MISMATCH]` 并每轮汇总一条 `[TIER_SHADOW_SUMMARY]` 计数日志。
4. `setup.py:515` `init_cache()` 后（Step 2）启动 Redis `dalton:user_roles:changed` 监听协程。

### 4.2 只导入名单内成员 + 首登与邀请精确写档规则

在 `DALTON_AUTH_MODE == "supabase"` 且 `roles_sealed == FALSE` 时，在单事务 `SET LOCAL lock_timeout = '5s'` + `pg_advisory_xact_lock` 下幂等执行（邮箱一律用 `LOWER(BTRIM(...))`）：

1. **导入只写今天在三份名单里的人，不写 `dalton_members`，未封存期间每次启动全量重算环境派生角色**：
   - 导入事务内先删除所有 `granted_by IN ('env_import', 'member_seed')` 的环境派生角色行（保留 `local` 模式及手工/邀请来源角色不受影响），再查询 `users`（排除 `system:dalton-company`）按当前三份名单重新写入：
     - `user_id ∈ DALTON_PM_USER_IDS` → 写入 `dalton_user_roles(tier='admin', granted_by='env_import')`；
     - 否则 `LOWER(BTRIM(COALESCE(email, '')))` 非空且 `∈ DALTON_ALLOWED_EMAILS` → 写入 `'internal'`；
     - 否则 `LOWER(BTRIM(COALESCE(email, '')))` 非空且 `∈ dalton_members`（只读） → 写入 `'external'`；
     - **不在上述任何名单里的人（含已移出名册的旧 `users` 行、空邮箱非 PM 行）：不留 `dalton_user_roles` 行**。
   - 未落 `users` 行的 PM 同步写入专用表 `dalton_pending_roles_by_uuid(source='pending_pm', tier='admin')`（不把白名单外的 PM 邮箱写入 `dalton_members` 或 `dalton_roster_pending`）。
   - 白名单同步写入专用表 **`dalton_roster_pending(email_norm, initial_tier='internal')`**（绝不写 `dalton_members`，确保回滚旧版时旧版在线准入不受影响）；写入时先按 `LOWER(BTRIM(email_norm))` 更新已有行（并折叠同规范邮箱重复行），再插入缺失项，避免同一邮箱留下两行。
2. **凭据持有人严格等于 `DALTON_PM_USER_IDS[0]`**：
   - 当 `holder_sealed == FALSE` 时，仅取 `pm_0 = pm_ids[0]`（绝不顺延 `pm_ids[1]`）：若 `pm_0` 在 `users` 表中，写入 `dalton_credential_holder(singleton_id=1, holder_user_id=pm_0)`（Step 2 时置 `holder_sealed=TRUE`）；若不在 `users` 表中，**清理旧的 `updated_by IN ('env_import', 'member_seed')` 持有人行、不写表且不封存**，这一项继续按今天的方式从环境变量读 `DALTON_PM_USER_IDS[0]`。
3. **首登补档与邀请兑换规则（不拿全局导入锁、兑换不预建 `users` 行、管理员只按 UUID 授予）**：
   - **兑换邀请不预建 `users` 行**：`local` 模式（`invites.py:935`）仍在单事务写入完整本地账号；`supabase` 模式（`invites.py:1075-1110`）仅将 Admin API 返回的 `supabase_user_id → invite_tier` 记入 `dalton_pending_roles_by_uuid(source='invite_redeem')`，**不预插 `users` 行**，保持受邀人首次 `/auth/sync` 正常走 `create_user_from_auth` 写入浏览器时区、`auth_provider` 与默认偏好（`auto_approve_handoffs`）。**管理员邀请只能走这条绑定 UUID 的兑换路径授 `'admin'`**。
   - **首登/同步补档**（`user.py:95,240` 建号事务及 `users.py:179` `/auth/sync` 已有用户分支，使用行级 `ON CONFLICT (user_id) DO NOTHING`，**不获取全局导入咨询锁，也不对 `dalton_roster_import_state` 加 `FOR UPDATE`**）按优先级只认三类来源（**绝不读邀请邮箱**）：
     ① `dalton_pending_roles_by_uuid`（按 UUID 精确主键匹配）：`source='pending_pm'` 授 `'admin'`（`granted_by='member_seed'`，若为 `PM[0]` 且未封存同步写持有人），`source='invite_redeem'` 授目标档位（`granted_by='invite_redeem'`），同时消费该待处理行；
     ② 否则查专用表 `dalton_roster_pending`（`LOWER(BTRIM(email_norm)) = LOWER(BTRIM(email))`）：命中则写入 `initial_tier`（受约束只可能是 `'internal'` 或 `'external'`，优先于 `dalton_members`，自动覆盖先受邀后进白名单者）；
     ③ 否则只读查 `dalton_members`（`LOWER(BTRIM(email)) = LOWER(BTRIM(email))`）：命中则写入 `'external'`；未命中则不写角色行。
4. **Step 1 不封存、Step 2 整批切换时封存（彻底消除旧 worker 漏写窗口）**：
   - **Step 1** 每次启动都幂等重跑导入但**保持 `roles_sealed=FALSE, holder_sealed=FALSE`**，环境变量仍是唯一权威；即使期间有旧 worker 处理了首登（只写 `users` 未写角色行），**Step 2 一次部署、全部 worker 一起切换**时，新版本启动钩子先跑最后一次全量导入（将该已在 `users` 中的成员补齐角色行）随即置 `roles_sealed=TRUE`（及 `PM[0]` 就位时 `holder_sealed=TRUE`），封存后全集群已无任何旧 worker，故旧 worker 首登漏写角色的窗口根本不存在。封存后环境变量不再兜底。

---

## 5. 网页端

- **接口与只给管理员守卫**：在 `src/dalton/app/router.py` 新增 `GET /api/v1/dalton/members` 与 `PATCH /api/v1/dalton/members/{user_id}`（`capabilities.py` 登记 `CORE_CAPABILITY`），统一挂 `AdminSessionUserId`（`deployment_credentials/auth.py:54-136`），仅允许交互式管理员网页会话，拒绝服务令牌、CLI 令牌、MCP PAT、OAuth 令牌与非管理员（`403`）。
- **防锁死与审计**：复用 `roles.set_user_role`（`roles.py:151-174`）按 `Level 0a` 锁序加 `FOR UPDATE`：禁降唯一剩余管理员（`409`）与当前 `dalton_credential_holder`（`409`），同事务写 `dalton_user_role_audit(action='set_tier')`，提交后清本进程缓存并发布 Redis 失效通知。
- **界面与三档邀请**：`DaltonTeamMembersPanel.tsx` 顶部挂载管理员专属 `DaltonMembersCard.tsx`（`#dalton-members`，注册进 `sections.ts` 搜索索引）；放开 `invites.py:490-518` 与 `DaltonInvitesCard.tsx:66,310` 的 `local` 限制，使全形态管理员均可签发三档邀请。
- **被改为 `external` 后的影响**：
  1. **网页会话**：登录态保留；后端路由与下一次工具调用在 `≤ 5s` 内按 `external` 执行。前端敏感面板在获焦时重刷（`useCallerIdentity.ts:487-510`）；普通页面侧栏在 `/credentials/status` 5 分钟 `staleTime` 过期后的下次挂载/重取、页面刷新或点击内部接口收到 `403`/`404` 触发 `revalidate()` 时收起，期间后端实时拦截越权访问。
  2. **MCP 令牌**：不吊销，每次调用实时经 `get_user_tier` 切入 `"external"` 限流并发桶与外部可见范围。
  3. **分享**：同事务置 `dalton_user_sharing.cos_rw_enabled = FALSE`；立即不可见同事工作区、本人工作区从同事 CoS 隐去；禁止新建内部/文件分享，作为访问者或属主的既有 `organization` 分享链接与工作区文件即时失效（`share_audience.py:151`、`share_access.py:185`），纯文本 `public` 分享保持只读。

---

## 6. 独立安装

- **1:1 统一且脚本免改**：独立安装（`DALTON_PROFILE=core`、`DALTON_AUTH_MODE=local`）直接共享 `dalton_user_roles`、`dalton_credential_holder`、审计表与网页「成员」页；`scripts/standalone/{init,upgrade,migrate,backup,restore,package_release}.sh` 无需修改。
- **历史迁移 `d068` 空库兼容**：`get_primary_admin_user_id_sync(sa_conn=conn)` 与 `feishu_migration.py:80-106` 先用 `to_regclass('public.dalton_roster_import_state')`（同 `access_tiers.py:368-383` `_exists()` 模式）探测表存在性，确保空库按顺序执行 `d068`（早于 `d073`）时绝不查询未建的 `d073` 表，查无主管理员安全跳过。

---

## 7. 分离原则

- **核心功能，名单只存数据库**：属于 `CORE_CAPABILITY`，源码、迁移与测试零包含 Everflow 成员邮箱或 UUID，不加任何新环境变量开关。
- **形态与能力唯一入口**：形态只用 `src.dalton.profile` 判断，能力只用 `src.dalton.capabilities` 判断。
- **上游 `DALTON-HOOK` 合规**：不改上游表；触及的上游文件（`src/server/app/{setup.py,users.py}`、`src/server/database/user.py`、`src/server/models/user.py`、`src/server/handlers/chat/ptc_run.py`、`web/src/hooks/useSetupGate.ts`、`web/src/pages/Settings/sections.ts`、`web/src/locales/settings/{zh-CN,en-US}.json`）均带 `check_hooks.sh` 已登记白名单钩子。

---

## 8. 分步计划

| 步骤 | 目标与线上行为变化 | 文件清单 | 验收测试 |
|---|---|---|---|
| **Step 1**<br/>迁移、非封存导入与后台批量影子比对<br/>（约 1h） | **线上行为与请求路径性能完全不变**。跑 `d073` 迁移（新增 `dalton_roster_import_state`、`dalton_roster_pending`、`dalton_pending_roles_by_uuid`、`dalton_user_role_audit`，不写 `dalton_members`）；每次启动全量重算 `granted_by IN ('env_import','member_seed')`（**不写封存标记**）；兑换邀请仅写 `dalton_pending_roles_by_uuid`（不预建 `users` 行），首登无全局锁按行幂等补档；后台独立短连接只读批量任务启动跑一次、之后每 30 分钟全量比对四项并输出 `[TIER_SHADOW_MISMATCH]` 与 `[TIER_SHADOW_SUMMARY]`。 | 1. `src/dalton/migrations/versions/d073_member_tier_import_and_audit.py`（新）<br/>2. `src/dalton/auth/roles.py`<br/>3. `src/dalton/database/members.py`<br/>4. `src/dalton/auth/bootstrap.py`<br/>5. `src/dalton/auth/tier_shadow.py`（新）<br/>6. `src/server/app/setup.py`<br/>7. `src/server/database/user.py`<br/>8. `src/server/app/users.py`<br/>9. `src/dalton/invites.py`<br/>10. `tests/unit/dalton/test_tier_import_and_shadow.py`（新） | 验证在线函数（`access_tiers`/`credentials`/`invites`/`oauth`）完全不访问新表；批量比对四项覆盖白名单外 PM（`removed`）与 `PM[0]` 未首登（跳过持有人/主管理员）；导入不写 `dalton_members`、移出名单重启清理 `env_import`/`member_seed` 且不伤 `local` 角色、兑换不建 `users` 行首登保留时区与默认偏好、规范化后同一邮箱只有一行。 |
| **Step 2**<br/>全 worker 封存导入并一次性切换全部读点<br/>（约 1.5h，24 文件） | **一次部署全部 worker 一起切换：启动最后跑一次导入并封存，随即切全量读路径至数据库（存量成员行为零变化）**。启用 5s 栅栏缓存 + Redis 广播、LKG 与 `/users/me` 冷启动降级、调度器认领前全量核验密钥、下一次工具调用实时读档及中性报错文案。`.env` 变量暂留备回滚但不再被读。 | 1. `src/dalton/auth/bootstrap.py`<br/>2. `src/dalton/access_tiers.py`<br/>3. `src/dalton/credentials.py`<br/>4. `src/dalton/deployment_credentials/auth.py`<br/>5. `src/dalton/deployment_credentials/feishu_migration.py`<br/>6. `src/dalton/auth/__init__.py`<br/>7. `src/dalton/invites.py`<br/>8. `src/dalton/settings.py`<br/>9. `src/dalton/sharing.py`<br/>10. `src/dalton/coverage/dedup.py`<br/>11. `src/dalton/coverage/locked_recheck.py`<br/>12. `src/dalton/database/company_automations.py`<br/>13. `src/dalton/monitors/db.py`<br/>14. `src/dalton/data_jobs/scheduler.py`<br/>15. `src/dalton/services/model_availability_watch.py`<br/>16. `src/dalton/conversations/render.py`<br/>17. `src/dalton/data_map/health.py`<br/>18. `src/dalton/services/openclaw_admin.py`<br/>19. `src/dalton/sandbox_caller_identity.py`<br/>20. `src/server/handlers/chat/ptc_run.py`<br/>21. `src/server/app/setup.py`<br/>22. `src/server/database/user.py`、`src/server/models/user.py`、`web/src/hooks/useSetupGate.ts`<br/>23. `src/dalton/app/router.py`、`src/dalton/app/internal_llm_router.py`、`src/dalton/autonomy/system_jobs.py`（报错文案）<br/>24. `tests/unit/dalton/test_access_tiers_unified_db.py`（新） | 验证空库跑 `d001..d073`（含 `d068`）通过；无角色行在属主/渠道/MCP OAuth 与今天完全一致；栅栏防并发回填；冷启动依赖凭据返 `503` 而 `/users/me` 返 `200`（状态显示暂时无法确认）；`container` 与 `host` 任务缺主管理员或缺任一声明密钥均留 `queued`；对话下一次工具调用新档生效。 |
| **Step 3**<br/>网页端「成员」页、改档接口与三档邀请<br/>（约 1h，11 文件） | **上线网页端成员管理与全形态三档邀请**。新增 `GET/PATCH /api/v1/dalton/members`、`DaltonMembersCard`，并在 `invites.py` + `DaltonInvitesCard` 开放 `supabase` 管理员三档邀请（兑换同事务按 UUID 落角色）。 | 1. `src/dalton/app/router.py`<br/>2. `src/dalton/capabilities.py`<br/>3. `src/dalton/invites.py`<br/>4. `web/src/pages/Settings/utils/daltonApi.ts`<br/>5. `web/src/pages/Settings/panels/dalton/DaltonMembersCard.tsx`（新）<br/>6. `web/src/pages/Settings/panels/dalton/DaltonTeamMembersPanel.tsx`<br/>7. `web/src/pages/Settings/panels/dalton/DaltonInvitesCard.tsx`<br/>8. `web/src/pages/Settings/sections.ts`<br/>9. `web/src/locales/settings/zh-CN.json`<br/>10. `web/src/locales/settings/en-US.json`<br/>11. `web/src/pages/Settings/panels/dalton/__tests__/DaltonMembersCard.test.tsx`（新） | 实机验证管理员列表与改档跨 worker 生效、末位管理员与持有人 `409`、非管理员与 PAT/CLI `403`、Supabase 三档邀请按 `supabase_user_id` 精确授 `admin`；`make lint`、`pnpm typecheck`、`check_hooks.sh --strict` 全绿。 |
| **Step 4**<br/>移除 `.env` 变量并清理遗留代码<br/>（约 0.5h，7 文件） | **线上行为不变**。确认生产库 `roles_sealed` 与 `holder_sealed` 均为 `TRUE` 后，从 `.env` 删除两个变量并移除遗留代码与脚本回退。 | 1. `src/dalton/settings.py`<br/>2. `src/dalton/auth/bootstrap.py`<br/>3. `src/dalton/credentials.py`<br/>4. `scripts/dalton/bridge_subprocess_env.py`<br/>5. `scripts/dalton/realrun/check_env.py`<br/>6. `scripts/dalton/realrun/_common.py`<br/>7. `scripts/dalton/ops/probe_workspace_dedup.py` | 全仓 `rg` 确认运行代码与脚本中 `DALTON_PM_USER_IDS` / `DALTON_ALLOWED_EMAILS` 清零；移除生产 `.env` 变量重启后全链路正常。 |

---

## 9. 风险与已知边界

1. **单次代码执行调用内的子进程档位边界（已知边界，不加规则处理）**：`ExecuteCode`（`code_execution.py:225`）在工具调用入口处绑定当次档位；若单次调用内部已经启动的沙箱命令仍在运行，或因自动补装缺包在同一调用内拉起第二次 Python 子进程（`execution.py:737`），仍沿用该次调用入口绑定的令牌直至本次工具调用结束，**降档在下一次工具调用时生效**。
2. **持有人 `PM[0]` 未落 `users` 表**：`holder_sealed` 保持 `FALSE` 并继续从 `.env` 读取 `DALTON_PM_USER_IDS[0]`；Step 4 删除 `.env` 变量前必须核实生产库 `holder_sealed == TRUE`。

---

## 10. 与审查意见的对照

### 第 1 轮审查对照
- **Codex 严重-1（按邮箱补档可能把 `admin` 授给同邮箱新 UUID，且不在白名单的 PM 邮箱会被放行）**：`initial_tier` 限为 `('internal', 'external')`，`admin` 仅按 UUID 授予，不把白名单外 PM 邮箱写入 `dalton_members`（§2.1、§4.2）。
- **Codex 高-1（`source='invite'` 白名单未首登行、无角色 `users` 属主分类、`PM[0]` 未落库持有人漂移）**：白名单无条件更新 `initial_tier='internal'`，非空邮箱无角色属主返 `'external'`，`PM[0]` 不在 `users` 不封存持有人（§3.2、§4.2）。
- **Codex 高-2（Step 2/3 双权威分裂，滚动部署旧 worker 漏写角色）**：Step 1 不封存并跑影子比对，Step 2 全 worker 一起部署时最后导入并封存、一次性切换全部读点（§4.2、§8）。
- **Codex 高-3（`setup.py:441` 查库早于连接池打开，且强制管理员数 ≥ 1 阻断空库首登）**：`:441` 不查库，移至 `:498` 连接池打开后检查，且 `< 1` 只打 `WARNING` 不阻断启动（§4.1）。
- **Codex 高-4（查库抖动使数据任务空密钥启动或 `aborted`，持有人抛 `503` 误伤 `/users/me`）**：持有人与主管理员加进程内 LKG，冷启动 `/users/me` 降级展示“暂时无法确认”，调度器认领前校验密钥（§3.2）。
- **Codex 高-5（运行中对话沿用轮次 `configurable["caller_tier"]` 签发内部令牌）**：去掉 `ptc_run.py:1509,1534` 轮次冻结，`sandbox_caller_identity.py:151-158` 每次工具调用按 `user_id` 走 5s 缓存读档（§3.3）。
- **Codex 中-1（漏排 `settings.py`、`openclaw_admin.py`、`feishu_migration.py`/`d068`、`realrun` 与 `bridge_subprocess_env.py`）**：在线读点全入 Step 2，遗留配置与脚本清理全入 Step 4，补 `d068` 表存在性探测（§6、§8）。
- **Codex 中-2（并发在途读在收到驱逐后回填旧档，`/auth/sync` 已有用户分支重试漏补角色）**：加单调时间戳栅栏阻止旧读回填，`/auth/sync` 新建与已有分支均幂等补档（§3.1、§4.2）。
- **Codex 低-1（前端 `useCallerIdentity` 焦点刷新仅限 `isSensitiveOpen`）**：如实区分敏感面板获焦刷新与普通侧栏 `staleTime` 过期后下次重取/`403` 刷新（§5）。
- **Grok 严重-1（未落 `users` 的 PM 首登被写成 `internal`，且持有人从 `[0]` 漂移到 `[1]`）**：未落库 PM 记入 `pending_pm_user_ids` 首登授 `admin`，持有人严格只认 `PM[0]`（§2.1、§4.2）。
- **Grok 高-1（已在 `dalton_members` 且 `source='invite'` 的白名单未登录邮箱被保留为 `external`）**：去掉 `WHERE source='env'` 限制，冲突时一律更新 `initial_tier='internal'`（§4.2）。
- **Grok 高-2（不在三份名单中的非空邮箱 `users` 行属主分类变成 `unknown`）**：`classify_owner_tier` 对无角色行但非空邮箱的 `users` 行返回 `'external'`（§3.2）。
- **Grok 高-3（原 Step 2 单独上线时旁路仍读环境变量造成分裂）**：Step 2 一次性切换核心入口与全部旁路读点（§8）。
- **Grok 高-4（数据库短暂失败时持有人与 `get_primary_admin_user_id` 抛 `503` 或返 `None` 误伤）**：启用进程内 LKG 兜底（§3.2）。
- **Grok 中-1（并发读与失效广播竞态把旧档写回 5 秒缓存）**：加入失效时间戳栅栏（§3.1）。
- **Grok 中-2（`company_automations.py:resolve_owner_tier_for_snapshot` 查询失败应上抛）**：核准函数名并保持查询异常原样上抛（§3.2）。
- **Grok 中-3（Step 1 提前封存风险，且 `feishu_migration.py` 与 `openclaw_admin.py` 未排入步骤）**：Step 1 不封存，两文件均排入 Step 2（§4.2、§8）。
- **Grok 低-1（SQL 邮箱比较缺少 `BTRIM`）**：全量 SQL 统一使用 `LOWER(BTRIM(...))`（§3.2、§4.2）。
- **Grok 低-2（`router.py:2522`、`system_jobs.py:1852,2773,3277`、`internal_llm_router.py:200` 报错文案残留变量名）**：排入 Step 2 改为中性文案（§8）。
- **Grok 疑似-1（活跃管理员数 ≥ 1 检查是否阻断启动）**：明确只打告警日志、不阻止启动（§4.1）。

### 第 2 轮审查对照
- **Codex d2 严重-1（原 §4.2 ② 按 `used_by_email` 补档会在 Step 3 把 `admin` 授给同邮箱的另一 UUID）**：已删掉按邀请邮箱补档逻辑；邀请兑换在同事务直接按已知 UUID 写角色行，管理员邀请只能走该 UUID 路径授 `admin`（§4.2.3）。
- **Codex d2 高-1（先核销旧邀请再进白名单的未首登成员命中旧邀请 `external`，且 Step 1 封存后旧 worker 首登漏写角色）**：删掉邀请邮箱补档后首登直读 `dalton_members.initial_tier='internal'`；且改为 Step 1 不封存、Step 2 全 worker 一起部署做最终导入并封存，消除旧 worker 漏写窗口（§4.2.3、§4.2.4）。
- **Codex d2 高-2（给名单外 `users` 行写角色使 MCP OAuth 存活检查由 `member_removed` 变 `active`，空邮箱属主由 `unknown` 变 `external`）**：导入只写三份名单内成员，名单外不写角色行；无角色行在 `classify_owner_tier`（空邮箱返 `unknown`）与 `oauth.py:_check_member_active`（返 `member_removed`）保持今天结果（§3.2.1、§4.2.1）。
- **Codex d2 高-3（`get_user_secrets_decrypted` 缺单个声明密钥时不报错仍进入 `starting`，且新 worker 持有人冷启动失败使 `/users/me` 报 `503`）**：认领前校验全部声明的 `required_secrets` 齐全且区分主管理员缺失与密钥缺失；冷启动依赖凭据请求返 `503`、`/users/me` 正常返 `200` 并标记状态“暂时无法确认”（§3.2.2、§3.2.3）。
- **Codex d2 高-4（单次 `ExecuteCode` 内缺包重跑 `execution.py:737` 仍用入口绑定的旧档位起新进程，且区分沙箱命令与 `research_client.py:350`）**：核准 `research_client.py:350` 引用；单次工具调用内部不加新规则，记入 §9 已知边界“降档在下一次工具调用时生效”（§1、§3.3、§9）。
- **Codex d2 步骤核对-1（Step 1 文件清单漏 `credentials.py`，`scheduler.py` 置 `starting` 实为 `:975`）**：Step 1 清单已补 `credentials.py`，`scheduler.py` 占槽与转 `starting` 行号已核准为 `:922-929` 与 `:975-984`（§3.2.3、§8）。
- **Codex d2 步骤核对-2（Step 3 文件清单漏 `invites.py`，且普通侧栏 5 分钟 `staleTime` 到点本身不自动发请求）**：Step 3 清单已补 `src/dalton/invites.py`，§5 已修正为 `staleTime` 过期后的下次挂载/重取或 `403` 刷新（§5、§8）。
- **Codex d2 步骤核对-3（空库执行 `d068` 早于 `d073`，若主管理员解析直查 `d073` 表会报错）**：明确在 `get_primary_admin_user_id_sync(sa_conn=conn)` / `feishu_migration.py` 先用 `to_regclass` 探测 `dalton_roster_import_state` 存在性（§6、§8）。
- **Grok d2 严重-1（§4.2.3 ② 用 `used_by_email` 套用邀请档位，同邮箱不同 `user_id` 会被写成 `admin`）**：已彻底删掉按邀请邮箱补档，首登只认 `pending_pm_user_ids`（UUID）与 `dalton_members.initial_tier`（仅 `internal`/`external`）（§4.2.3）。
- **Grok d2 高-1（白名单上已核销旧邀请但未首登者被 ② 优先写成 `external`）**：删掉 ② 后首登直接命中 `dalton_members.initial_tier='internal'`，与今天一致（§4.2.3）。
- **Grok d2 高-2（给空邮箱非 PM 的既有 `users` 行写 `external` 角色使属主分类从 `unknown` 变 `external`）**：导入不给名单外/空邮箱非 PM 行写角色，读路径对空邮箱无角色行返回 `'unknown'`（§3.2.1、§4.2.1）。
- **Grok d2 高-3（给已移出名册的 `users` 行写角色使渠道名册存活检查从 `removed` 变回 `active`）**：导入只写当前在三份名单里的人，已移出名册者无角色行且不在 `dalton_members` 中，`check_team_member_status_live` 保持返回 `'removed'`（§3.2.1、§4.2.1）。
- **Grok d2 高-4（`scheduler.py:867-902` 仅覆盖容器低内存分支，`host` 任务仍会在占槽 `:922-929` 与转 `starting` `:975-984` 之后取密钥）**：改在 `:922-929` 占槽事务前、`container` 分支外对 `container` 与 `host` 统一校验全部 `required_secrets`（§3.2.3）。

### Step 1 实施审查对照（第 2 轮结构调整）
- **Codex / Grok 高-1（影子比对挂在请求路径，同步查库阻塞事件循环且复用业务事务失败会打废原事务）**：删除 `access_tiers.py`、`credentials.py`、`invites.py`、`oauth.py` 全部在线影子调用；改由 `src/dalton/auth/tier_shadow.py` 后台批量任务（启动 + 每 30 分钟）以独立短连接、`READ ONLY` + `statement_timeout` 只读全量比对四项并输出汇总计数；同时对齐白名单外 PM 存活为 `'removed'`、`PM[0]` 未首登跳过持有人/主管理员比对（§4.1、§8）。
- **Codex 高-2（导入向 `dalton_members` 写 `source='env'` 污染旧版在线准入、回滚不安全）**：导入绝不写 `dalton_members`，改写独立表 `dalton_roster_pending(email_norm, initial_tier)` 与 `dalton_pending_roles_by_uuid`；首登依次查 `dalton_pending_roles_by_uuid`、`dalton_roster_pending`、只读 `dalton_members`（§2.1、§4.2）。
- **Codex / Grok 高-3（Supabase 邀请兑换预建 `users` 行导致首次 `/auth/sync` 跳过时区、`auth_provider` 与默认偏好初始化）**：兑换仅写 `dalton_pending_roles_by_uuid(source='invite_redeem')`，不预建 `users` 行，首登仍走 `create_user_from_auth` 建号并补写角色（§2.1、§4.2）。
- **Codex / Grok 高-4（未封存期间移出名单后，首登写入的 `granted_by='member_seed'` 角色行残留）**：未封存导入事务内统一删除 `granted_by IN ('env_import', 'member_seed')` 后按当前名单重算（`local` / 手工 / 邀请来源角色按 `granted_by` 保留不受影响），`PM[0]` 缺席时亦清理旧 env 持有人行（§4.2）。
- **Codex 中-5/6（邮箱键规范化防双行、首登不拿全局导入锁）**：`sync_roster_pending_emails` 先按 `LOWER(BTRIM(email_norm))` 更新已有行再插入缺失项；首登补档改用行级 `ON CONFLICT (user_id) DO NOTHING`，不取全局咨询锁也不锁 `dalton_roster_import_state`，启动导入增加 `SET LOCAL lock_timeout = '5s'`（§4.2）。
