# Lane 245 设计：管理员在成员页删除成员（可选保留数据与 30 天回收站）

## 1. 背景、现状与产品规则（文件:行号）

### 1.1 已有基础（Lane 198 已上线能力）

- **角色、凭据持有人与角色审计**：成员档位统一存储在 `dalton_user_roles(user_id, tier, granted_by, created_at, updated_at)`（取值仅限 `'admin' | 'internal' | 'external'`），团队凭据持有人存储在单行表 `dalton_credential_holder(singleton_id=1, holder_user_id)`（外键带 `ON DELETE RESTRICT` 级联限制保护，`src/dalton/migrations/versions/d047_local_auth_and_roles.py:49-70`）；只追加角色审计表 `dalton_user_role_audit` 已包含 `'remove_member'` 动作枚举并挂有防篡改触发器 `trg_dalton_user_role_audit_append_only`（`src/dalton/migrations/versions/d073_member_tier_import_and_audit.py:85-139`）。
- **防锁死锁序（`Level 0a`）**：`src/dalton/auth/roles.py:280-305,349-380` 按字典序锁定 `dalton_user_roles WHERE tier = 'admin' OR user_id = %s ORDER BY user_id COLLATE "C" ASC FOR UPDATE`，再对 `dalton_credential_holder WHERE singleton_id = 1 FOR SHARE` 加共享锁，对唯一剩余管理员与当前凭据持有人统一返回 HTTP 409（资源状态冲突响应码）。
- **成员页与角色缓存广播**：后端已在 `src/dalton/app/router.py:3308-3406` 暴露 `GET /api/v1/dalton/members` 与 `PATCH /api/v1/dalton/members/{user_id}`（在 `src/dalton/capabilities.py:2630-2631` 登记 `CORE_CAPABILITY` 哨兵），统一挂 `AdminSessionUserId`（仅放行管理员交互式网页会话，`src/dalton/deployment_credentials/auth.py:53-136`）；前端在 `web/src/pages/Settings/panels/dalton/DaltonTeamMembersPanel.tsx:7-16` 渲染 `DaltonMembersCard.tsx`；跨进程角色缓存（5 秒 TTL，Time-To-Live 缓存存活有效期，`src/dalton/access_tiers.py:55`）经 Redis Pub/Sub（发布/订阅消息通道）频道 `dalton:user_roles:changed` 配合单调时钟栅栏驱逐。
- **迁移链水位**：上游迁移最新为 `157`（`migrations/versions/157_unpin_deleted_automation_threads.py`），Dalton 迁移最新为 `d074`（`src/dalton/migrations/versions/d074_tier_policy_earnings_calendar.py`），下一可用编号为 **`d075`**。

### 1.2 现状缺口

1. **删除角色行无法阻断全部身份入口**：无角色行时 `get_user_tier` 回落为 `'external'`（`src/dalton/access_tiers.py:861-880`），本地登录 `authenticate_local_login` 用 `await get_user_role(...) or "external"` 照常建会话（`src/dalton/auth/sessions.py:551,680`）；Supabase JWT（JSON Web Token，JSON 网络令牌）校验 `verify_dalton_token`（`src/dalton/auth/__init__.py:569`）调 `is_team_member`（`src/dalton/invites.py:185`）存在 60 秒正向缓存 `_positive_member_cache`；上游请求准入 `admit_caller`（`src/server/utils/api.py:123`）在 `not teams_door_open()`（`:134`）时提前返回，`get_user_id_any_state`（`:161`）的服务令牌分支在 `:176` 直接返回，且渠道路由的两个用户解析函数 `_resolve_internal_user_id`（`src/dalton/app/channels_router.py:125`）与 `_resolve_optional_internal_user_id`（`:142`）各自解析身份。
2. **封存资产交付出口与已建立长连接仍需门禁**：公开监控版本文件 `serve_public_monitor_file`（`src/dalton/monitors/service.py:2660`）、匿名实时数据 `read_public_monitor_data`（`:2869`）、监控与共享文档权限判断 `can_view_monitor`（`src/dalton/monitors/permissions.py:70,84`）及 `can_view_shared_document`（`src/dalton/monitors/shared_documents.py:377,389`）在 `visibility == 'public'` 分支直接放行；组织分享 `admits_member`（`src/server/services/share_audience.py:137`）可读 5 秒角色缓存或平台成员关系；产物代理 `_owner_file`（`src/server/preview_proxy/artifacts.py:229`）与聊天附件沙箱中转 `prepare_sandbox_object_download`（`src/dalton/services/chat_uploads.py:371`）需核验真实工作区属主；`supabase` 模式下已建立的聊天 SSE（Server-Sent Events，服务端推送事件流）与行情 WebSocket（全双工长连接协议）缺少吊销复验。
3. **运行态、覆盖单元与对象寻址约束**：受管自动任务启动路径 `begin_execution_if_not_deleted`（`src/server/database/automation_executions.py:609-639`）按「先锁 `automation_executions`、再锁 `automations`」加锁；团队覆盖单元 `dalton_coverage_units.lead_analyst_user_id` 带 `NOT NULL` 约束（`src/dalton/migrations/versions/d041_team_coverage_units.py:483-488`）；工作区文件读取 `resolve_file_bytes`（`src/server/services/persistence/resolve.py:38-78`）按当前 `workspaces.user_id` 拼接 S3/MinIO（兼容 Amazon S3 协议的对象存储服务）路径 `blobs/{user_id}/{sha256}`（`src/server/database/blob_keys.py:74,163-176`），而转录历史文件、产物版本文件与个人云盘内容均保存独立块属主列。

### 1.3 产品规则与三种处置模式

管理员在「设置 → 团队管理 → 成员」点击某成员「删除」，在普通确认弹窗中选择「保留数据」或「不保留数据」（弹窗清晰列出所选方式的后果）并确认后，按被删成员当前档位与所选方式进入三种模式：

| 管理员选择 | 被删成员原档位 | 账本模式（`mode`） | 阶段一提交即刻状态 | 核心处置结果 |
|---|---|---|---|---|
| **保留数据** | 外部成员（`external`） | `seal_external` | `phase = 'sealed'`（随时可恢复） | 同一事务切断全部入口、清个人连接与密钥、暂停全部个人自动任务；业务数据原地留在原 `user_id` 下对全员隐藏；恢复成员时原样归还并重算未来任务触发时间。 |
| **不保留数据** | 任意档位（`admin` / `internal` / `external`） | `trash_30d` | `phase = 'trashed'`（30 天内随时可撤回） | 同一事务切断全部入口、清个人连接与密钥、暂停全部个人自动任务；独立事务解绑活跃覆盖单元 `workspace_id`；数据原地留在回收站 30 天，到期自动彻底删除。 |
| **保留数据** | 内部成员（`admin` / `internal`） | `transfer_to_admin` | `phase = 'transferring'` | 同一事务切断全部入口、清个人连接与密钥、暂停个人自动任务；后台完成停稳、复制工作区文件块、过户六类核心资产至执行管理员名下并恢复任务原启停状态后，最终删除原账号。 |

---

## 2. 状态账本与增量迁移 `d075`

### 2.1 单一账本表 + 复用角色审计表 + `dalton_bootstrap_state` 外键解除与降级规则

新增迁移 `src/dalton/migrations/versions/d075_member_removals.py`（`down_revision = "d074"`，设 `SET LOCAL lock_timeout = '5s'`），保持上游 `users` 表零改动：

1. **解除 `dalton_bootstrap_state.completed_by_user_id` 的 `ON DELETE RESTRICT` 外键并明确降级处理**：
   - `src/dalton/migrations/versions/d047_local_auth_and_roles.py:136` 在单行表 `dalton_bootstrap_state` 上定义了 `completed_by_user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE RESTRICT`（初始化状态检查仅判断单行是否存在，`src/dalton/auth/bootstrap.py:102`）。
   - `d075` 在 `upgrade()` 中删除该外键约束（保留 `completed_by_user_id TEXT NOT NULL` 历史执行人原值，团队凭据持有人 `dalton_credential_holder` 在 `src/dalton/migrations/versions/d047_local_auth_and_roles.py:66` 的独立 `ON DELETE RESTRICT` 继续保留生效）。
   - **降级规则（`downgrade()`）**：先查询 `dalton_bootstrap_state` 的 `completed_by_user_id` 是否仍存在于 `users(user_id)`；若存在则重建该 `ON DELETE RESTRICT` 外键；若原初始化执行人账号已被硬删，保留历史 `completed_by_user_id` 原值并显式抛出不可降级异常拒绝该降级。
2. **`dalton_member_removals`（成员删除、封存、回收站与持久待办唯一权威账本）**：
   - `removal_id UUID PRIMARY KEY DEFAULT gen_random_uuid()`（UUID，通用唯一识别码）
   - `target_user_id VARCHAR(255) NOT NULL`（省去对 `users` 的外键，确保账号物理删除后账本永久保留）
   - `actor_user_id VARCHAR(255) NOT NULL`（执行删除的管理员 `user_id`；`transfer_to_admin` 下即为资产接收人）
   - `mode TEXT NOT NULL CHECK (mode IN ('transfer_to_admin', 'seal_external', 'trash_30d'))`
   - `phase TEXT NOT NULL CHECK (phase IN ('transferring', 'completed', 'sealed', 'trashed', 'restored', 'purging', 'purged'))`
   - `step TEXT NOT NULL DEFAULT 'pending_ops'`，各流程步骤取值唯一固定：
     - 封存 / 回收站：`pending_ops` → `done`；
     - 30 天到期清理（固定顺序，以 §11.3 为准）：**`purge_prepare` → `purge_sandboxes` → `purge_checkpoints` → `purge_db` → `purge_storage` → `purge_auth` → `done`**；
     - 内部过户：`stop_and_backup` → `copy_ws_blobs` → `transfer_db` → `transfer_store` → `retire_source_user` → `done`。
   - `previous_tier TEXT NOT NULL CHECK (previous_tier IN ('admin', 'internal', 'external'))`
   - `email_snapshot TEXT NOT NULL CHECK (email_snapshot = LOWER(BTRIM(email_snapshot)))`
   - `name_snapshot TEXT NULL`
   - `removed_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`
   - `purge_after TIMESTAMPTZ NULL`（`trash_30d` 模式在阶段一直接设为 `clock_timestamp() + INTERVAL '30 days'`）
   - `settled_at TIMESTAMPTZ NULL`
   - `restored_by_user_id VARCHAR(255) NULL`、`restored_at TIMESTAMPTZ NULL`
   - `runtime_stopped BOOLEAN NOT NULL DEFAULT FALSE`（持久待办位：在途轮次、命令、预览、沙箱电脑与共享/自有数据令牌已停稳结算）
   - `supabase_synced BOOLEAN NOT NULL DEFAULT FALSE`（持久待办位：云端 Supabase 账号已收敛至当前 `phase` 期望的封禁/解封状态；`local` 模式置 `TRUE`）
   - `coverage_unbound BOOLEAN NOT NULL DEFAULT FALSE`（持久待办位：`trash_30d` 下工作区绑定的活跃覆盖单元已完成独立事务解绑；其余模式置 `TRUE`）
   - `coverage_restored BOOLEAN NOT NULL DEFAULT TRUE`（持久待办位：`trash_30d` 撤回后若存在待还原覆盖单元绑定则置 `FALSE`，独立事务还原完成后置 `TRUE`）
   - `attempt_gen BIGINT NOT NULL DEFAULT 0`（认领租约与撤回时单调递增的代际号，参照 `src/dalton/database/user_integrations.py:1019`）
   - `lease_owner TEXT NULL`、`lease_expires_at TIMESTAMPTZ NULL`
   - `attempt_count INTEGER NOT NULL DEFAULT 0`、`next_retry_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`、`last_error TEXT NULL`
   - `automation_snapshot JSONB NOT NULL DEFAULT '[]'::jsonb`（JSONB，PostgreSQL 二进制 JSON 存储类型；保存阶段一暂停前的个人自动任务原状态）
   - `summary_json JSONB NOT NULL DEFAULT '{}'::jsonb`（保存覆盖单元解绑前快照、到期清理前固化的非内容寻址对象清单等幂等元数据）
   - `updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`
   - **索引**：
     - `uq_dalton_member_removals_active_user ON dalton_member_removals (target_user_id) WHERE phase IN ('transferring', 'sealed', 'trashed', 'purging')`：保证同一用户至多一条活跃阻断记录；
     - `idx_dalton_member_removals_email_active ON dalton_member_removals (email_snapshot) WHERE phase IN ('transferring', 'sealed', 'trashed', 'purging')`：供名册导入、首登补种与邀请提示按邮箱查询；
     - `idx_dalton_member_removals_worker_due ON dalton_member_removals (next_retry_at, removal_id) WHERE phase IN ('transferring', 'purging') OR NOT runtime_stopped OR NOT supabase_synced OR NOT coverage_unbound OR NOT coverage_restored`：供后台 worker 扫描待办；
     - `idx_dalton_member_removals_trash_expiry ON dalton_member_removals (purge_after, removal_id) WHERE phase = 'trashed'`：供 30 天到期认领扫描。
3. **审计统一复用 `dalton_user_role_audit` + 账本行**：
   - 阶段一发起删除时在同一事务向 `dalton_user_role_audit` 追加 `action = 'remove_member', previous_tier = <原档位>, new_tier = NULL`；撤回删除或解封外部成员时追加 `action = 'set_tier', previous_tier = NULL, new_tier = <恢复档位>`；所选 `mode`、操作人与各阶段时间戳由 `dalton_member_removals` 账本行承载。

### 2.2 状态流转与远端待办解耦

```mermaid
stateDiagram-v2
    [*] --> sealed: 外部成员 + 保留数据（阶段一提交即落定，随时可恢复）
    [*] --> trashed: 任意成员 + 不保留数据（阶段一提交即落定并算 purge_after，30 天内可撤回）
    [*] --> transferring: 内部成员 + 保留数据（Step 4 上线后开放）

    sealed --> restored: 管理员点「恢复成员」（attempt_gen+1 清旧租约 + 写回角色名册）
    trashed --> restored: 未到期时管理员点「撤回删除」（attempt_gen+1 + 持久待办恢复覆盖绑定）
    trashed --> purging: clock_timestamp() >= purge_after 时原子递增 attempt_gen 接管租约
    purging --> purged: prepare -> sandboxes -> checkpoints -> db -> storage -> auth 全部完成（身份与个人配置清空、私有内容删除、账号匿名化，见 §11）
    transferring --> completed: 停稳 + 复制工作区块 + 六项过户 + 恢复任务 + 原号退役完成
```

---

## 3. 全量数据清单与归属分类（两套迁移全表核对）

### 3.1 级联删除链（随 `DELETE FROM users` 自动级联，清理代码免重复点名）

经核对 `migrations/versions/001..157` 与 `src/dalton/migrations/versions/d001..d074`，以下表持有指向 `users(user_id)` 的 `ON DELETE CASCADE` 外键（FK，Foreign Key 数据库外键约束）或挂在其级联子表链上，在执行 `DELETE FROM users WHERE user_id = %s` 时由数据库自动级联清理：

- **直接 `REFERENCES users(user_id) ON DELETE CASCADE`**：
  `user_preferences`（`001`）、`user_api_keys`（`001`）、`watchlists` 及子表 `watchlist_items`（`001`）、`user_portfolios`（`001`）、`workspaces`（`001`）、`automations` 及子表 `automation_executions`（`001`）、`computers`（`046`）、`trading_permissions`（`061`）、`workspace_moves`（`079`）、`push_devices`（`102`）、`claude_code_custody`（`105`）、`claude_code_plan`（`111`）、`user_firecrawl_accounts` / `metered_vendor_calls` / `relayed_sources`（`131`）、`home_away`（`133`）、`home_handbacks`（`134`）、`onboarding_progress`（`135`）、`shared_workspace_members`（`141`）、`shared_thread_reads`（`142`）、`drive_spaces`（`150`）、`dalton_user_roles` / `dalton_local_credentials` / `dalton_local_sessions` / `dalton_local_refresh_tokens`（`d047`）。
- **经 `workspaces` 级联（`ON DELETE CASCADE`）**：
  `workspace_files`（`001`）、`workspace_vault_secrets`（`003`）、`workspace_mcp_servers` / `workspace_mcp_tool_schemas`（`012`）、`chart_annotations`（`014`）、`sandbox_egress_grants`（`025`）、`share_links`（`049`/`101`）及其子表 `artifact_versions` / `artifact_version_files` / `artifact_comments` / `artifact_comment_messages` / `artifact_comment_reads` / `artifact_comment_pictures`（`101`/`156`）与 `org_library_items`（`139`）、`dalton_monitors` 及子表 `dalton_monitor_members` / `dalton_monitor_data` / `dalton_monitor_versions` / `dalton_monitor_publish_runs`（`d038`/`d039`，经 `share_links` 级联）、`dalton_shared_documents` 及子表 `dalton_shared_document_members`（`d060`，经 `share_links` 级联）、`dalton_workspace_sharing`（`d018`）、`dalton_workspace_settings`（`d028`）、`conversation_threads`（`001`）。
- **经 `conversation_threads` 级联（`ON DELETE CASCADE`）**：
  `conversation_queries` / `conversation_responses` 及子表 `conversation_feedback` / `provenance_records` / `hook_outbox` / `subagent_runs` / `turn_slices`（`001`/`013`/`017`/`020`/`064`）、`subagent_tasks` / `task_run_slices`（`020`/`064`）、`thread_transcripts` 及子表 `thread_transcript_files`（`056`）、`market_watch_targets`（`077`）、`wakeups`（`082`）、`command_runs`（`090`）、`idle_compactions`（`108`）、`thread_search_turns`（`115`）、`dalton_thread_integration_touches`（`d064`）。另 `conversation_threads.workspace_shared_by` 对 `users` 为 `ON DELETE SET NULL`（`146`）。
- **经 `computers` 与 `drive_spaces` 级联（`ON DELETE CASCADE`）**：
  `livefs_tokens` / `livefs_links`（`057`）、`computer_data_tokens`（`076`）、`computer_runs`（`088`）、`computer_cli_tokens`（`099`）、`computer_cli_calls`（`100`）；`drive_entries` / `drive_contents` / `drive_versions` / `drive_uploads`（`150`）、`drive_memos` / `drive_memo_events` / `drive_memo_changes` / `drive_extracts` / `drive_line_counts` / `drive_version_epochs` / `drive_attributions`（`154`）。

### 3.2 全领域数据处置矩阵（真实表名、裸 `user_id` 表与对象存储）

| 领域 | 真实表名 / 存储键（附归属列与外键形态） | 转给管理员（`transfer_to_admin`） | 原地封存（`seal_external`） | 进回收站后删除（`trash_30d`） |
|---|---|---|---|---|

> 说明：表中「不保留数据」列里到期（30 天）才执行的删除，以 §6.2（身份与个人配置）和 §11（私有内容）为准；第 5 行的私有内容口径在 §11.1 细化。

| **1. 名册、邀请与角色** | `dalton_user_roles`（FK 级联）、`dalton_members(email)`、`dalton_roster_pending(email_norm)`、`dalton_pending_roles_by_uuid(user_id)`、`dalton_invites(created_by_user_id)` | **阶段一同事务**：删角色与名册四表对应行；将该成员创建的未核销 `dalton_invites`（`used_at IS NULL AND revoked_at IS NULL`）置 `revoked_at = clock_timestamp()`。 | **阶段一同事务**：同左；原档位 `'external'` 与规范化邮箱存于 `dalton_member_removals`。 | **阶段一同事务**：同左；30 天内撤回按账本快照写回角色与 `dalton_members`。 |
| **2. 会话、平台与网关凭据** | `dalton_local_sessions` / `dalton_local_refresh_tokens` / `dalton_local_credentials`（FK 级联）；平台 PAT（Personal Access Token，个人访问令牌，Redis 30s 缓存，`src/server/auth/pats.py:49`）；`dalton_mcp_pats` / `dalton_mcp_oauth_grants` / `dalton_mcp_oauth_refresh_tokens`（裸 `user_id`，`d070`/`d072`）及 Redis MCP（Model Context Protocol，模型上下文协议）授权码；`computer_cli_tokens` / `computer_data_tokens` / `livefs_tokens` | **阶段一同事务**：调 `revoke_all_user_sessions` 吊销本地会话并执行 `DELETE FROM dalton_local_refresh_tokens WHERE user_id = %s`；`dalton_mcp_pats` / `grants` / `refresh_tokens` 置 `revoked_at = clock_timestamp()`；删除该用户自有电脑的 `computer_cli_tokens` 与 `livefs_tokens`；对自有电脑及**以该成员身份签发令牌的共享电脑**统一按 `member=target_user_id` 登记 `computer_data_tokens` 撤销墓碑（后台调 `data_tokens.settle` 向平台结算）；过户完随 `users` 级联删 `dalton_local_credentials`。 | **阶段一同事务**：同左吊销全部会话与自有/共享电脑令牌；保留 `dalton_local_credentials` 供恢复后用原密码登录。 | **阶段一同事务**：同左吊销全部会话与令牌；30 天内保留 `dalton_local_credentials`，**到期清理**显式删无 FK 的 `dalton_mcp_*` 令牌行，其余随 `users` 级联清理。 |
| **3. 个人连接、渠道与个人配置** | 个人集成（裸列，`d064`）：`dalton_user_integrations(user_id)`、`dalton_user_integration_oauth_states(user_id)`、`dalton_user_integration_pending_confirmations(user_id)`、`dalton_integration_action_approvals(caller_user_id)`、`dalton_integration_purge_ledger(user_id)` | **阶段一同事务**：删除 `dalton_user_integrations`、`oauth_states`、`pending_confirmations`，过期未决 `action_approvals`，向 `dalton_integration_purge_ledger` 写入远端 OAuth（开放授权协议）撤销待办；并在 `_finalize_connection`（`src/dalton/services/user_integrations_oauth.py:1446`）生命周期锁内最终写入处查一次账本拦截在途回调；过户完删残留裸行。 | **阶段一同事务**：同左立即清除本地授权、拦截在途回调并排队远端撤销。 | **阶段一同事务**：同左立即清除并排队远端撤销；**到期清理**显式删除上述裸 `user_id` 残余行。 |
| | 渠道网关（裸列，`d030`..`d069`）：`dalton_channel_identities(user_id)`、`dalton_channel_user_settings(user_id)`、`dalton_channel_bind_codes(user_id)`、`dalton_channel_session_generations(dalton_user_id)`、`dalton_channel_action_tokens(dalton_user_id)`、`dalton_channel_thread_watches(dalton_user_id)`、`dalton_channel_background_runs(dalton_user_id)`、`dalton_channel_context_menu_drafts(dalton_user_id)`、`dalton_channel_deliveries(user_id)`、`dalton_channel_inbound_events(dalton_user_id)`、`dalton_channel_automation_runs(user_id)`、微信 `dalton_channel_weixin_accounts` / `account_tokens` / `context_tokens` / `login_sessions` / `state` | **阶段一同事务**：调 `revoke_weixin_account_on_member_removed_in_tx` 禁用微信账号并关 watch，删除飞书/Discord 个人 `identities`、`bind_codes`、`weixin_context_tokens`，清空 `channel_user_settings.apps`，过期未消费 `action_tokens` 与 `context_menu_drafts`，关闭私聊 `thread_watches`（保留团队群 `dalton_channel_chat_bindings`）；过户完清理原成员个人 `dalton_channel_*` 裸表行。 | **阶段一同事务**：同左解绑个人渠道、清空个人投递目标、关闭私聊监听，团队群绑定原样保留。 | **阶段一同事务**：同左解绑切断；**到期清理**显式删除该成员个人 `dalton_channel_*` 裸表行（保留团队群 `chat_bindings`、`bot_topics`、`interrupt_resumes` 与 `weixin_audit_logs` 历史记录）。 |
| | 自带密钥、插件与偏好：FK 级联表（`user_api_keys`、`claude_code_custody`、`claude_code_plan`、`user_firecrawl_accounts`、`push_devices`、`trading_permissions`）+ **裸 `user_id` 表**：`user_oauth_tokens`（`001`）、`user_vault_secrets` / `user_mcp_oauth_connections` / `user_mcp_tool_schemas`（`025`）、`user_mcp_builtin_disables`（`027`）、`mcp_oauth_pending`（`067`）、`mcp_description_jobs`（`098`）、`user_subagents`（`070`）、`user_ssh_keys`（`083`）、`ssh_tunnels`（`084`）、`dalton_plugin_disable_overrides`（`d045`）、`dalton_user_settings`（`d028`）、以及带内部 `RESTRICT` 的 `user_plugins`（`028`）与其子表 `user_mcp_servers`（`012`）、`user_skills`（`026`，含对象 `user-skills/{uid}/{hash}.zip`）、`plugin_subagents`（`071`） | **阶段一同事务**：立即删除 `user_api_keys`（BYOK，Bring Your Own Key 自带模型密钥）、`user_oauth_tokens`、`claude_code_custody`、`user_vault_secrets`、`user_mcp_oauth_connections`、`mcp_oauth_pending`、`user_firecrawl_accounts`、`user_ssh_keys`（SSH，Secure Shell 安全外壳远程连接协议密钥）、`ssh_tunnels`；过户完退役原账号时，先删 `user_mcp_servers`、`user_skills`（及 `user-skills/{uid}/*`）、`plugin_subagents`，再删 `user_plugins` 与其余个人裸表行。 | **阶段一同事务**：立即删除上述全部个人密钥、OAuth 连接、Vault 密钥与 SSH 密钥/隧道；其余个人插件/技能/偏好原地保留。 | **阶段一同事务**：立即删除全部个人密钥、OAuth 连接、Vault 与 SSH 密钥/隧道；**到期清理**按「先 `user_mcp_servers` / `user_skills`（含 S3 `user-skills/{uid}/*`）/ `plugin_subagents` → 后 `user_plugins`」及上述全部裸 `user_id` 表显式删除，FK 表随 `users` 级联清理。 |
| **4. 工作区、电脑与云盘** | `workspaces`、`computers`、`drive_spaces`（均 FK 级联）及裸表 `workspace_file_blobs(user_id, sha256)`（`039`）、`workspace_file_uploads(user_id)`（`089`，含 `uploads/{uid}/{upload_id}`） | 停止全部电脑、放弃未完成 `workspace_file_uploads`；复制 `workspace_files` 引用的对象块后将非空 `workspaces`（含转化后的非空源 `Home`）与非空 `drive_spaces`（转 `kind='team'`）改绑 `user_id = actor_user_id`；`computers` 留原用户名下随删号级联回收。 | 停机并清理未完成 `workspace_file_uploads`，工作区、电脑与云盘原地封存。 | **30 天内**：停机并清理未完成上传，原地隐藏。<br/>**到期清理**：销毁云沙箱实例；`users` 级联删除后，内容寻址块交现有 `WorkspaceFileGCService` 行锁复验 `REFERENCED_SQL` 后回收。 |
| **5. 对话、文件上传、转录与记忆** | `conversation_threads`（随 `workspaces` 级联；共享工作区内私有线程满足 `created_by = uid AND workspace_shared_at IS NULL`，`146`）；裸表 `chat_attachments(user_id)`（`123`，`private-media/attachments/{id}/{name}`）、`dalton_chat_file_uploads(user_id)`（`d033`，`private-media/chat-uploads/{ws_id}/{id}/{name}`）、`dalton_transcription_jobs(created_by_user_id)`（`d022`，真实对象列为 **`source_object_key`** 与 **`result_object_key`**）、渠道截图 `channel-snapshots/{thread_id}/...`、`dalton_conversation_cards(owner)` / `dalton_conversation_processed` / `dalton_conversation_runs`（`d009`）、`dalton_conversation_digest_versions(user_id)`（`d065`）、`dalton_wiki_ingests(user_id)`（`d017`）；检查点库 `checkpoints` / `checkpoint_blobs` / `checkpoint_writes` 与 `store`（含 `memo/{uid}/*`） | 对话线程、`checkpoints`、聊天附件、转录对象及渠道截图全部挂在迁出 `workspace_id` / `thread_id` 下，保持原存储位置供管理员继续回放；重写迁出工作区的 `store` 工作区记忆前缀及 `dalton_conversation_cards.owner` / `digest_versions.user_id`；删原成员个人 `store` 记忆 `(label, "memory")`；备忘录先搬进云盘再随云盘过户；共享工作区内未分享私有线程改归管理员并保持私有（D3(b)）。以 §11.2、§11.5 的 4d–4f 为准。 | 取消在途轮次，全部原地封存。 | **30 天内**：取消在途轮次，原地隐藏。<br/>**到期清理**（范围与识别口径以 §11.1 为准）：基于待删工作区 `W_del` 与待删线程 `T_del`（排除共享工作区已分享线程、同事的线程与有出版物的工作区），反查保留线程的实际引用，**仅删除未被任何保留线程/保留工作区引用**的 `chat_attachments.object_key`、`dalton_chat_file_uploads.object_key`、`dalton_transcription_jobs` 的 `source_object_key` / `result_object_key`（保护共享线程中同事仍可读的转录，`src/dalton/services/transcriptions.py:410`）、`channel-snapshots/{tid}/*` 与 `memo/{uid}/*`；删 `T_del` 检查点与计划里冻结的 `store` 命名空间（不含有出版物工作区的工作区记忆）。 |
| **6. 自动任务与提醒** | `automations` / `automation_executions`（FK 级联）、`wakeups` / `market_watch_targets`（随线程级联）、裸表 `dalton_notify_deliveries(user_id)`（`d014`）、`dalton_failure_notices(recipient_user_id)` 及子表 `dalton_failure_notice_targets`（`d062`）、`dalton_price_move_firings(user_id)`（`d013`） | **阶段一同事务暂停**个人自动任务并快照原状态；过户步将 `scope <> 'company'` 的 `automations.user_id` 改绑为 `actor_user_id`（`file_name` 重名用 `restored_file_name`）并按原状态恢复、重算未来 `next_run_at`；公司任务（`user_id = 'system:dalton-company'`，含 `metadata.watchlist_owner_user_id`）保持原样，沿用 `src/dalton/watchlist/task_owner.py:285` 既有负责人失效跳过与管理员通知路径；个人历史通知裸行随删号清理。 | **阶段一同事务暂停**个人自动任务并存快照；恢复时按原状态重算未来 `next_run_at`。 | **阶段一同事务暂停**个人自动任务并存快照；**到期清理**删除上述裸 `user_id` 通知记录，`automations` 随 `users` 级联删除。 |
| **7. 共享、监控与覆盖登记** | `shared_workspaces` / `shared_workspace_members`（FK 级联）、`dalton_user_sharing(user_id)`（裸表，`d020`，控制 CoS Chief of Staff 幕僚长读写开关）；`dalton_monitors(owner_user_id)` / `dalton_shared_documents(owner_user_id)`（经 `share_links` 随工作区级联；成员表 `dalton_monitor_members(user_id)`、`dalton_shared_document_members(user_id)` 为裸 `user_id`）；`dalton_coverage_units`（`d023`/`d041`，`lead_analyst_user_id` 与 `created_by_user_id` 均 `NOT NULL` 无用户 FK）、`dalton_sector_members`（`d025`）、`dalton_cross_unit_requests(owner_user_id)`（`d026`） | 置 `dalton_user_sharing.cos_rw_enabled = FALSE`（删号时删行），清理其在他人面板/文档的 `dalton_monitor_members` / `dalton_shared_document_members`；随工作区过户同步更新 `dalton_monitors.owner_user_id`、`dalton_shared_documents.owner_user_id` 以及 `dalton_coverage_units` 的 `owner_user_id` 与 `lead_analyst_user_id` 为 `actor_user_id`（`src/dalton/migrations/versions/d038_monitors.py:24` `slug` 全局唯一、`src/dalton/migrations/versions/d041_team_coverage_units.py:506` `(kind, slug) WHERE status='active'` 唯一，均免改名；保留 `created_by_user_id` 历史署名）。 | 置 `cos_rw_enabled = FALSE`；面板、共享文档与协作关系原地封存并由可见性门禁全量隐藏。 | **阶段一后独立事务**：对绑定在待回收工作区上的活跃 `dalton_coverage_units` 解绑 `workspace_id = NULL`（行业单元清投影），并将 `owner_user_id` / `lead_analyst_user_id` 为该成员的单元改指 `actor_user_id`（原值记入 `summary_json`，30 天撤回通过 `coverage_restored` 待办还原）；**到期清理**删 `dalton_user_sharing`、`dalton_monitor_members`、`dalton_shared_document_members`、`dalton_cross_unit_requests` 裸行，自有面板与文档随工作区级联删除。 |
| **8. 自选股、预算与计量审计** | 个人自选股与日计划（裸 `user_id`）：`dalton_coverage` / `dalton_coverage_groups` / `dalton_earnings_calendar_mirror`（`d015`）、`dalton_watchlist_tier_policies` / `reconcile_jobs` / `custom_columns` / `views` / `user_state` / `confirm_snapshots`（`d056`/`d074`）、`dalton_daily_plans`（`d006`/`d008`）；预算（裸 `user_id`，`d001`）：`dalton_budget_config`、`dalton_budget_task_caps`、`dalton_budget_reservations`；合规、计量与历史署名（裸列）：`dalton_publish_requests` / `dalton_publications` / `dalton_publication_files`（`d005`）、`dalton_knowledge_versions` / `dalton_verdicts`（`d003`）、`dalton_llm_journal` / `dalton_llm_journal_attempts` / `dalton_provider_events`（`d007`/`d044`）、`dalton_mcp_audit_logs`（`d070`）、`conversation_usages`（`001`）、`market_insights`（`001`）、`order_attempts`（`043`）、`trading_permission_events`（`061`）、`activity_events`（`137`）、`dalton_report_issues`（`d021`）、`dalton_report_delivery_confirmations` / `hitl_snapshots`（`d057`） | 取消未完结 `dalton_watchlist_reconcile_jobs` 并结算 `dalton_budget_reservations`；个人自选股、日计划与个人预算配置留原账号在过户完成后显式删除；工作区内的知识库、裁决与正式发布物随 `workspace_id` 归管理员可见；历史计量与审计署名保留原值。 | 取消运行中 `reconcile_jobs` 并结算在途 `budget_reservations`，其余原地封存。 | **阶段一**结算在途 `budget_reservations` 并取消 `reconcile_jobs`；**到期清理**显式删除个人自选股全表（先 `dalton_coverage` 后 `dalton_coverage_groups`）、`dalton_daily_plans`、`dalton_budget_*`、无正式出版物引用的草稿 `dalton_publish_requests`；防篡改合规出版物与团队计量/安全审计表保留历史署名。 |

### 3.3 精简过户规则（`transfer_to_admin`，Step 4 上线）

过户严格遵循「保留业务主键 ID、个人配置与电脑留原账号回收、写入事务内复验接收人有效、全部过户落定后再删除原 `users` 行」原则：

1. **过户写入事务内锁定并复验接收人**：
   - 在 `transfer_db` 切换资产归属的同一事务开头，按排序 `Level 0a` 锁定接收人 `actor_user_id` 的 `dalton_user_roles` 行（与其自身的删除事务串行互斥），复验接收人仍持有 `tier = 'admin'` 且未命中 `dalton_member_removals` 活跃阻断态；若接收人在此期间已被其他管理员移入回收站或降级，立即中止过户、将源资产完整保留在原账号下并记录错误告警。
2. **工作区与源 `Home` 转换（`workspaces`）**：
   - 保持 `workspace_id` 不变，对话线程（`conversation_threads`）、产物与分享链接（`share_links`）均挂载于 `workspace_id` 下自动归属管理员。
   - **源 `Home` 与替身处置**：`Home` 由 `uuid5(HOME_WORKSPACE_NAMESPACE, user_id)` 识别，且 `is_home_row` 对任意 `status = 'unbound'` 行返回 `True`（`src/server/database/home_workspace.py:49,122-128`）。确认 `.home-stand-in` 无未同步文件与在途运行引用后墓碑化；源 `Home` 若含对话线程、工作区文件或自动任务，将其 `status` 若为 `'unbound'` 则改为 `'stopped'`，用 `first_free_name(f"{member_label} - Home", admin_taken_keys)` 分配新名称并重算 `name_key`（让出 `'home'`）作为普通工作区过户，若为空则墓碑化。
   - **重名与离线 SSH 等待重试**：普通工作区 `name_key`（NFC，Unicode 标准合成规范化并大小写折叠键）冲突时用 `first_free_name` 去重，统一解绑旧电脑置 `computer_id = NULL, files_restore_incomplete_at = NOW()`；若源工作区位于离线的个人 SSH 机器且仍有未镜像至对象存储的文件，账本停留在 `stop_and_backup` 按退避周期等待源机上线完成既有备份后自动重试。
3. **工作区文件块按 `workspace_file_blobs.byte_len` 精确复制**：
   - `workspace_files` 的 `blob_sha256` 与打包块 `pack_sha256` 均按当前 `workspaces.user_id` 寻址（`src/server/services/persistence/resolve.py:38-78`、`restore.py:565,574`）。在切换 `workspaces.user_id` 前，关联查询 `workspace_file_blobs` 按 `(target_user_id, sha256)` 取出**完整对象字节长度 `byte_len`**（`migrations/versions/039_workspace_file_blobs.py:44`，避免误用单个成员文件的 `file_size`），批量调用幂等的 `store_blob_by_copy(actor_user_id, sha256, blob_key(target_user_id, sha256), byte_len)`（`src/server/database/workspace_file_blobs.py:175`）。
   - `thread_transcript_files.user_id`（`src/server/services/livefs/history.py:194`）、`artifact_version_files.user_id`（`src/server/database/artifacts/versions.py:648`、`src/server/preview_proxy/artifacts.py:447`）与 `drive_contents.blob_user_id`（`src/server/services/drive/__init__.py:340`）保留各自块属主列沿旧键读取，并由 `REFERENCED_SQL`（`src/server/database/blob_keys.py:170-175`）持续保护；无引用的旧工作区块交由 `WorkspaceFileGCService` 自动回收。
4. **自动任务（`automations`）**：
   - 仅迁移 `user_id = target_user_id AND scope <> 'company' AND deleted_at IS NULL` 的个人任务，重名 `file_name` 用 `src/dalton/services/automation_recycle.py:104` 的 `restored_file_name(file_name, shortid)` 改名，更新 `automations.user_id = actor_user_id`，并在过户完成时按阶段一快照恢复原启停状态、重算未来 `next_run_at`。
5. **个人云盘原地转交并接入沙箱挂载列表**：
   - 对存在存活条目的源个人空间，在同一过户事务内执行 `UPDATE drive_spaces SET kind = 'team', user_id = %(actor_user_id)s WHERE space_id = %(space_id)s AND user_id = %(target_user_id)s`，保持 `space_id`、路径与 `drive_contents(space_id, sha256)` 复合外键（`migrations/versions/150_drive.py:58-75`、`154_drive_memos.py:126-156`）恒定。
   - 同步在 `src/server/services/drive/service.py`（`reach` `:135` 与 `spaces` `:159`）放行属主名下 `kind = 'team'` 空间，并在沙箱挂载列表 `src/server/app/drive_mount.py:255-271`（`list_spaces`）对 `s.kind == "team"` 空间输出 `{"ref": s.space_id, "name": s.space_id, "id": s.space_id}`（个人盘保持 `"personal"`），使沙箱守护进程加载该空间 manifest 并挂载至 `.agents/drive/<space_id>/`。
6. **工作区记忆、监控面板与覆盖单元**：
   - LangGraph Store（键值命名空间持久化存储）仅将迁出工作区的 `f"{store_label(target_user_id)}.workspaces.{store_label(ws_id)}.memory"`（`src/harness/agent/backends/langgraph_store.py:153,171`）重写为 `store_label(actor_user_id)` 前缀；`dalton_monitors` 与 `dalton_shared_documents` 更新 `owner_user_id = actor_user_id`；`dalton_coverage_units` 更新 `owner_user_id = actor_user_id` 与 `lead_analyst_user_id = actor_user_id`。

---

## 4. 登录侧与全入口阶段一即时切断

阶段一事务提交的同一时刻，以下全部入口以 PostgreSQL `dalton_member_removals` 为唯一权威真值立即拒绝被删成员：

| 入口类别 | 现有代码路径（文件:行号） | 阶段一即时切断机制 |
|---|---|---|
| **1. 本地网页登录、刷新与会话复验** | `authenticate_local_login`（`src/dalton/auth/sessions.py:551,620`）、`refresh_local_session`（`:696,746`）、`verify_local_session_active`（`:427`） | ① 阶段一同事务在 `account_advisory_lock_key(uid)` 下调 `revoke_all_user_sessions`（`:1058`）吊销全部会话行，并显式执行 `DELETE FROM dalton_local_refresh_tokens WHERE user_id = %s`；<br/>② 在 `:620` 账户锁内登录、`:746` 刷新旋转与 `:427` 每次请求复验中，**仅检查是否命中 `dalton_member_removals` 活跃阻断态**（命中返 HTTP 403 禁止访问响应码，保留既有无角色行账号回落 `'external'` 的行为不变，确保 Step 1a 空账本上线零行为变化）。 |
| **2. Supabase JWT 与 `/auth/sync` 建号补种** | `verify_dalton_token`（`src/dalton/auth/__init__.py:569,611`）、`is_team_member`（`src/dalton/invites.py:185`）、`sync_user`（`src/server/app/users.py:159`）、`seed_user_role_on_first_login`（`src/dalton/auth/roles.py:623`）、`import_env_roster_to_db`（`src/dalton/auth/bootstrap.py:230`） | ① `verify_dalton_token` 查 `dalton_member_removals` 活跃阻断态（命中返 `403`），并为 `invites.py` 60 秒 `_positive_member_cache` 补单调时钟失效栅栏；<br/>② 阶段一删角色与名册四表、撤销该成员创建的未核销 `dalton_invites`；`sync_user`、`seed_user_role_on_first_login`、`redeem_invite` 与 `import_env_roster_to_db` 遇到命中活跃账本的 `user_id` 或 `email_snapshot` 跳过写回；<br/>③ 云端 Supabase Admin API（管理端后台接口）封禁（`ban_duration: "876600h"`，阻断 Refresh Token 刷新令牌）/ 解封（`"none"`）作为 `supabase_synced` 持久待办异步收敛。 |
| **3. 统一准入 `admit_caller` 与 `get_user_id_any_state`** | `admit_caller`（`src/server/utils/api.py:123`）、`get_user_id_any_state`（`:161,170-176`）、`get_current_user`（`src/server/app/users.py:288`） | ① 在 `admit_caller` 的 **`if not teams_door_open(): return`（`:134`）提前返回之前**校验删除账本；<br/>② 在 `get_user_id_any_state` 的**服务令牌分支 `:176` `return user_id` 之前**校验删除账本（其余本地会话与 Supabase JWT 分支已由各自校验函数拦截），完整覆盖 `GET /users/me` 等 `AnyStateUserId` 路由。 |
| **4. 已建立的聊天 SSE 与行情 WebSocket 流** | `create_local_sse_session_watch`（`src/dalton/auth/dispatch.py:290`，由 `src/server/app/threads/messaging.py:1596` 调用）、`check_ws_local_session_or_close`（`:1001`）与 `start_ws_session_revocation_watch`（`:1026`，由 `src/server/app/market_data_ws.py:466,528` 调用） | 扩展 `dispatch.py` 中的 SSE 与 WebSocket 监控器：在 `supabase` 模式下同样记录连接 `user_id` 并按周期（及 Redis 广播唤醒）复验 `dalton_member_removals`，命中阻断态立即结束聊天 SSE 流并以 `1008` 关闭已连接的行情 WebSocket。 |
| **5. 渠道网关两个用户解析入口与在途投递** | `_resolve_internal_user_id`（`src/dalton/app/channels_router.py:125`）、`_resolve_optional_internal_user_id`（`:142`，覆盖 `POST /channels/internal/session/command` `:1486` 等路由）、入站解析（`src/dalton/database/channel_gateway.py:2693`）、投递复验（`:1367`） | **在 `_resolve_internal_user_id` 与 `_resolve_optional_internal_user_id` 两个共享解析函数内统一查删除账本**（覆盖全部带 `X-Service-Token` 的渠道内部调用，免去按路由逐条加检查），配合阶段一解绑身份、过期 `action_tokens` 及投递发送前复验拦截在途消息。 |
| **6. 平台 PAT、MCP、CLI、自有及共享电脑数据令牌、LiveFS 与个人 OAuth 回调** | `get_principal`（`src/server/dependencies/principal.py:164`）、`mcp_gateway/oauth.py:1407`（`_db_rotate_refresh_token`）、`cli_tokens.revoke`（`src/server/services/cli_tokens.py:178`）、`computer_data_tokens.revoke`（`src/server/database/computer_data_tokens.py:155`）、`livefs_tokens.delete_token`（`src/server/database/livefs_tokens.py:200`）、`mount_calls.caller`（`src/server/app/mount_calls.py:39,68`）、`_finalize_connection`（`src/dalton/services/user_integrations_oauth.py:1446`） | ① PAT、CLI（Command-Line Interface 命令行工具）令牌与 LiveFS（沙箱实时文件挂载层）挂载请求均经 `admit_caller` 本地即时返回 `403`；<br/>② 阶段一同事务删除自有电脑 `computer_cli_tokens` 与 `livefs_tokens`，并对**自有电脑及以该成员身份签发过、仍在有效期内的全部数据令牌**（含当前令牌行已被他人轮次替换的共享电脑，按签发记录而非当前 `t.user_id` 选取）按 `member=target_user_id` 调用 `computer_data_tokens.revoke` 写入撤销墓碑，墓碑写入复用阶段一连接、随阶段一同提交或回滚（后台调 `data_tokens.settle` 完成平台结算）；<br/>③ 阶段一同事务置 `dalton_mcp_*` `revoked_at`，并在 `_db_rotate_refresh_token`（`:1407`）与授权码兑换处查账本；<br/>④ 在个人集成 `_finalize_connection`（`:1446`）生命周期锁内最终落库前查一次删除账本，拦截删除前已通过入口的在途 OAuth 回调。 |
| **7. 封存资产全部真实交付处** | `serves_public_links`（`src/server/services/account.py:345`，阶段判断 `:371`）、`admits_member`（`src/server/services/share_audience.py:137`）、`src/server/preview_proxy/artifacts.py:229,256,329`、`serve_public_monitor_file`（`src/dalton/monitors/service.py:2660`）、`read_public_monitor_data`（`:2869`）、`can_view_monitor`（`src/dalton/monitors/permissions.py:70`）、`can_view_shared_document`（`src/dalton/monitors/shared_documents.py:377,1120`）、`prepare_sandbox_object_download`（`src/dalton/services/chat_uploads.py:371,389`） | ① `serves_public_links(owner_id)` 对 `sealed | trashed | purging` 属主返 `False`；**`admits_member(viewer_id, owner_id)` 在入口同时校验 `viewer_id` 与 `owner_id` 均未命中删除账本**（覆盖 Dalton 5s 缓存分支与平台成员分支）；<br/>② `artifacts.py` 用 `artifact_workspace_id` + `get_workspace` 取**工作区当前属主 `w.user_id`** 校验删除账本门禁，**读对象字节继续使用版本文件行自身的 `stored.user_id`**（`:447`）；<br/>③ 监控与共享文档在 **`serve_public_monitor_file`（`:2660`，含公开版本文件与探针）、`read_public_monitor_data`（`:2869`）、`can_view_monitor`（`:84` `public` 分支前）、`can_view_shared_document`（`:389` `public` 分支前）及 `authorize_unshared_link_via_dalton_document`（`:1120`）** 全部拒绝处于 `sealed | trashed | purging` 的 `owner_user_id`；<br/>④ 聊天附件沙箱中转 `prepare_sandbox_object_download`（`:389` `claims["uid"]` 为 `upload_id`）从查出的上传行取 `row["user_id"]` 并联查 `row["workspace_id"]` 的工作区当前属主 `workspaces.user_id`，核验实际属主未命中删除账本后再流式返回字节。 |
| **8. 自动任务暂停与全部在途轮次取消** | `claim_due_automations`（`src/server/database/automation.py:1182`）、`AutomationExecutor.execute`（`src/server/services/automation_executor.py:1338,1438`）、`post_notification_turn`（`src/server/services/report_back/notify_turn.py:640`）、`src/server/services/account_suspension.py:131-150` | ① **三种模式均在阶段一同事务暂停个人自动任务**并跳过 `pending`/`waiting` 执行；`claim_due_automations`、`AutomationExecutor.execute`（`:1438` 开跑前复验处）与 `post_notification_turn` 补查账本；<br/>② 阶段一提交后立即调用 `stop_removed_member_work(user_id)`：**不按开始时间筛选（`started_before=None`）**，取消该用户当前**所有未结束**的轮次（`open_runs_of_user`）、子任务（`open_task_runs_of_user`）与后台命令（`command_runs`），撤销 `preview_capabilities`。 |

---

## 5. 执行方式：阶段一原子切断 + 代际租约持久待办

### 5.1 阶段一同步事务锁序（对齐执行行与任务行顺序 + 如实复用微信 helper）

阶段一在单个数据库事务（`SET LOCAL lock_timeout = '5s'`）内执行，全程隔离 `dalton_coverage_units FOR UPDATE`（遵守 `src/dalton/database/coverage_units.py:10` 约束）：

1. **模型目录共享锁（最外层）**：`await acquire_catalog_shared_lock(conn)`（`src/dalton/autonomy/schedule.py:143`）。
2. **目标账户会话咨询锁**：`SELECT pg_advisory_xact_lock(account_advisory_lock_key(target_user_id))`（与 `revoke_all_user_sessions` 同事务可重入）。
3. **锁层 `0a`（锁内复验执行人与目标成员）**：
   - `SELECT user_id, tier FROM dalton_user_roles WHERE tier = 'admin' OR user_id = ANY(%s) ORDER BY user_id COLLATE "C" ASC FOR UPDATE`（传入 `[actor_user_id, target_user_id]`）；
   - 当场复验 `actor_user_id` 仍持有 `tier = 'admin'` 且未命中 `dalton_member_removals` 阻断态（否则回滚返 `403`）；验证 `target_user_id != actor_user_id`（`409`）、删除后剩余活跃管理员 `>= 1`（`409`）；`SELECT holder_user_id FROM dalton_credential_holder WHERE singleton_id = 1 FOR SHARE` 验证非当前凭据持有人（`409`）。
4. **渠道解绑（复用现有微信 helper 实际锁层顺序）**：
   - 先锁 `Level 1`（`lock_user_settings_in_tx(cur, [target_user_id])`）清空 `dalton_channel_user_settings.apps`，**随即调用**现有的 `revoke_weixin_account_on_member_removed_in_tx`，微信解绑完成后再清理飞书/Discord 个人 `dalton_channel_identities`、`dalton_channel_session_generations`（`Level 6`）及私聊 `dalton_channel_thread_watches`、`dalton_channel_action_tokens`（`Level 7`），保持渠道锁层只升不降；所调用的 helper 为 `revoke_weixin_account_on_member_removed_in_tx`（`src/dalton/database/weixin_multi_account.py:1670-1753`，其内部按既有实现依次获取 `Level 1` 可重入锁 → `Level 3a` `dalton_channel_weixin_accounts` → `Level 4` `_supersede_pending_login_sessions_in_tx` → `Level 3b` `lock_weixin_bot_and_users_in_tx` → `Level 6/7` 推进微信代际并关 watch → 末尾 `Level 8` `dalton_channel_weixin_config FOR UPDATE`）。
5. **自动任务与执行行锁序（同时相容软删除、`begin_execution_if_not_deleted`、LiveFS 与调度认领）**：
   - 先取得两条用户级咨询锁，再按与 `begin_execution_if_not_deleted` 同向的行锁顺序加锁，并在暂停后复扫新认领的执行：
     ① 调用 `await auto_db.lock_user_automations(target_user_id, conn=conn)`（`src/server/database/automation.py:703`，与 LiveFS/计划写路径 `catalog_shared → lock_user_automations → lock_user_profile` 同序），紧接着调用 `await lock_user_profile(cur, target_user_id)`（`src/server/database/user_lock.py:25`，与 REST `DELETE /automations/{id}` 软删除路径 `src/dalton/services/automation_recycle.py:682` 的 `lock_user_preferences → automations FOR UPDATE → automation_executions FOR UPDATE` 在触碰任何行锁前即完全串行，消除与软删除的 AB-BA 死锁；且模型目录退役持 `catalog_exclusive` 与步骤 1 `catalog_shared` 互斥）；
     ② `SELECT e.automation_execution_id FROM automation_executions e JOIN automations a ON a.automation_id = e.automation_id WHERE a.user_id = %s AND a.scope <> 'company' AND a.deleted_at IS NULL AND e.status IN ('pending', 'waiting') ORDER BY e.automation_execution_id FOR UPDATE OF e`（与 `src/server/database/automation_executions.py:609-639` 保持「先执行行、后任务行」同向）；
     ③ `SELECT ... FROM automations WHERE user_id = %s AND scope <> 'company' AND deleted_at IS NULL ORDER BY automation_id FOR UPDATE`；
     ④ 保存 `automation_snapshot`，将步骤 ② 锁定的执行行置为 `status = 'skipped'`，将个人 `automations`（含当时正处于 `executing` 的行）统一置为 `status = 'paused', next_run_at = NULL`；随后对已锁定的个人 `automation_id` 执行二次 `SELECT ... FROM automation_executions WHERE automation_id = ANY(%s) AND status IN ('pending', 'waiting') ORDER BY automation_execution_id FOR UPDATE SKIP LOCKED` 并一并置 `status = 'skipped'`（捕获步骤 ② 与 ③ 之间由调度 `claim_due_automations` 新写入且可能被心跳临时锁住的 `pending` 执行）；结算未决 `dalton_budget_reservations`，关闭未完结 `dalton_watchlist_reconcile_jobs`，停用 `wakeups` 与 `market_watch_targets`。
6. **名册、令牌、个人密钥清理与账本落库**：
   - 删角色与名册四表、撤销未核销 `dalton_invites`；吊销 `dalton_local_sessions` 并 `DELETE FROM dalton_local_refresh_tokens`；置 `dalton_mcp_*` `revoked_at`；删自有电脑 `computer_cli_tokens` / `livefs_tokens`，按 `member=target_user_id` 写入自有及共享电脑 `computer_data_tokens` 撤销墓碑；删个人连接与自带密钥；写入 `dalton_member_removals`（`sealed` / `trashed` / `transferring`）与 `dalton_user_role_audit(action='remove_member')`。
7. **提交后即时动作**：驱逐本进程缓存、广播 Redis `dalton:user_roles:changed`、触发 `stop_removed_member_work(target_user_id)` 并唤醒 `MemberRemovalWorker`。

### 5.2 多 Worker 代际租约（`attempt_gen`）与应用库同事务推进

遵循 `src/server/AGENTS.md:39-50` 多 worker 规范与 `src/dalton/database/user_integrations.py:1019-1060`：

1. **CAS（Compare-And-Swap，比较并交换原子更新）递增代际认领**：
   `MemberRemovalWorker` 在 `src/server/app/lifespan.py:1121` 的 `lifespan`（FastAPI 应用生命周期管理器）中启动（收到唤醒立即扫描，空闲每 `30s` 轮询兜底；旧版本 worker 仅认领自身已支持的 `mode`），认领时原子递增 `attempt_gen`：
   ```sql
   UPDATE dalton_member_removals
   SET attempt_gen = attempt_gen + 1,
       lease_owner = %(worker_id)s,
       lease_expires_at = clock_timestamp() + INTERVAL '120 seconds',
       updated_at = clock_timestamp()
   WHERE removal_id = (
       SELECT removal_id
       FROM dalton_member_removals
       WHERE (phase IN ('transferring', 'purging')
              OR NOT runtime_stopped OR NOT supabase_synced
              OR NOT coverage_unbound OR NOT coverage_restored)
         AND mode = ANY(%(supported_modes)s)
         AND next_retry_at <= clock_timestamp()
         AND (lease_expires_at IS NULL OR lease_expires_at <= clock_timestamp())
       ORDER BY next_retry_at ASC, removal_id ASC
       FOR UPDATE SKIP LOCKED
       LIMIT 1
   )
   RETURNING *;
   ```
2. **代际、阶段、步骤与租约有效期的统一围栏**：
   - **续租、失败回写与终态更新**：均携带 `WHERE removal_id = %(id)s AND attempt_gen = %(gen)s AND phase = %(expected_phase)s AND step = %(expected_step)s`（续租与分域提交同时要求 `lease_expires_at > clock_timestamp()`）。
   - **应用库业务写入与 `step` 同事务提交**：应用库内的每个分域步骤（覆盖解绑/恢复、`transfer_db`、`purge_db`）均在同一个 PostgreSQL 事务末尾执行上述带代际与租约围栏的账本 `UPDATE`；若 `rowcount == 0`，当场 `ROLLBACK` 整个事务。检查点库（`checkpointer_pool()`）与对象存储位于独立存储池，通过单向幂等删除 + 重试覆盖中断窗口。
   - **Supabase 状态收敛**：在 `pg_advisory_xact_lock(hashtext('dalton_supabase_sync:' || target_user_id))` 下读取最新 `phase`：`sealed | trashed | transferring` → 调 `ban_duration: "876600h"`；`restored` → 调 `ban_duration: "none"`，核验代际未变后置 `supabase_synced = TRUE`（物理注销 `DELETE` 仅由到期清理的 `purge_auth` 与过户收尾的 `retire_source_user` 发出）。

---

## 6. 30 天回收站、撤回、外部解封与到期彻底清理

### 6.1 撤回与外部解封（递增代际废止旧认领 + 持久待办恢复覆盖绑定）

管理员调用 `POST /api/v1/dalton/members/{user_id}/restore` 恢复处于 `trashed`（未满 30 天）或 `sealed` 的成员：

1. **按数据库时钟互斥转换并递增 `attempt_gen` 清空旧租约**：
   - 在 `acquire_catalog_shared_lock` → `account_advisory_lock_key` → `Level 0a`（锁内复验执行管理员资格）事务内，原子更新账本行：
     ```sql
     UPDATE dalton_member_removals
     SET phase = 'restored',
         step = 'done',
         attempt_gen = attempt_gen + 1,
         lease_owner = NULL,
         lease_expires_at = NULL,
         runtime_stopped = TRUE,
         coverage_unbound = TRUE,
         coverage_restored = CASE
             WHEN jsonb_array_length(COALESCE(summary_json->'unbound_coverage_units', '[]'::jsonb)) > 0
             THEN FALSE ELSE TRUE END,
         supabase_synced = %(is_local)s,
         restored_by_user_id = %(actor)s,
         restored_at = clock_timestamp(),
         settled_at = clock_timestamp(),
         next_retry_at = clock_timestamp(),
         updated_at = clock_timestamp()
     WHERE target_user_id = %(uid)s
       AND (phase = 'sealed' OR (phase = 'trashed' AND purge_after > clock_timestamp()))
     RETURNING *;
     ```
   - `attempt_gen + 1` 与清空租约使任何正在跑停机或封禁的旧 worker 续租与回写立即失效，`runtime_stopped = TRUE` 确保后续 worker 停止对该恢复行执行停机；若已满 30 天被转为 `purging` 则更新返回空并响应 `409`。
2. **写回角色名册、持久恢复覆盖绑定与重算自动任务**：
   - 同事务按 `previous_tier` 写回 `dalton_user_roles` 与 `dalton_members`，追加 `dalton_user_role_audit(action='set_tier')`；
   - 同事务在 `auto_db.lock_user_automations` 下读取 `automation_snapshot`，通过 `src/dalton/services/automation_recycle.py:124` 的 `decide_effective_state` 与 `AutomationScheduler.calculate_first_run(cron_expression, tz_name)`（`src/server/services/automation_scheduler.py:383`）恢复原启停意图并重算当前时刻之后的下一次触发（跳过封存期历史计划）；个人连接与密钥维持已清除状态；
   - 若 `coverage_restored = FALSE`，提交后立即在独立事务（及 `MemberRemovalWorker` 持久兜底扫描 `NOT coverage_restored`）中将仍处于 `status = 'active' AND workspace_id IS NULL` 的覆盖单元还原原 `workspace_id`、`owner_user_id` 与 `lead_analyst_user_id`（行业单元重建投影）并置 `coverage_restored = TRUE`，避免跨事务崩溃丢失恢复操作。

### 6.2 30 天到期清理（关闭登录、清个人配置、删除私有内容与账号匿名化）

后台到期巡检使用完整租约接管语句认领已满 30 天的回收站记录（代际加一使任何残留停稳 worker 立即失效）：

```sql
UPDATE dalton_member_removals
SET phase = 'purging',
    step = 'purge_prepare',
    attempt_gen = attempt_gen + 1,
    lease_owner = %(worker_id)s,
    lease_expires_at = clock_timestamp() + INTERVAL '120 seconds',
    updated_at = clock_timestamp()
WHERE removal_id = (
    SELECT removal_id
    FROM dalton_member_removals
    WHERE phase = 'trashed'
      AND purge_after <= clock_timestamp()
    ORDER BY purge_after ASC, removal_id ASC
    FOR UPDATE SKIP LOCKED
    LIMIT 1
)
RETURNING *;
```

认领后按 §11.3 的固定顺序推进，每步校验 `attempt_gen`、当前 `step` 与未过期租约。下面只写身份与个人配置部分；`purge_sandboxes`、`purge_checkpoints`、`purge_storage` 与 `purge_db` 里的内容删除见 §11.3、§11.4：

1. **`purge_prepare`（复核停稳）**：
   - 若 `coverage_unbound = FALSE` 或 `runtime_stopped = FALSE`，由本步接手完成覆盖单元独立事务解绑与停稳核验并保持在 `purge_prepare`；二者均为 `TRUE` 后写入删除计划（§11.4）并推进至 **`purge_sandboxes`**。
2. **`purge_db`（删除个人凭据与配置 + 原地匿名化 `users`）**：
   - 在应用库单个事务内（持 `account_advisory_lock_key(target_uid)`）：
     - 删除本地登录凭据、会话、刷新令牌与角色（`dalton_local_refresh_tokens`、`dalton_local_sessions`、`dalton_local_credentials`、`dalton_user_roles`、`dalton_pending_roles_by_uuid`）；
     - 删除个人 MCP 授权与 PAT（`dalton_mcp_oauth_refresh_tokens`、`dalton_mcp_oauth_grants`、`dalton_mcp_pats`）、个人集成及 OAuth 态（`dalton_user_integrations`、`dalton_user_integration_oauth_states`、`dalton_user_integration_pending_confirmations`）；
     - 删除个人渠道身份与绑定表（`dalton_channel_weixin_account_tokens`、`dalton_channel_weixin_login_sessions`、`dalton_channel_identities`、`dalton_channel_user_settings`、`dalton_channel_bind_codes`；微信账号行 `dalton_channel_weixin_accounts` 保留，账本经外键引用它），**不删除任何投递、入站事件、自动任务运行、会话代际、监听或动作令牌等账本**；
     - 删除个人自带密钥、OAuth 令牌、Vault 密钥、个人 MCP 连接器、SSH 密钥及个人设置偏好（`user_api_keys`、`user_oauth_tokens`、`user_vault_secrets`、`user_ssh_keys`、`ssh_tunnels`、`user_mcp_servers` / `user_mcp_tool_schemas` / `user_mcp_builtin_disables`、`user_preferences`、`dalton_user_settings`、`onboarding_progress`、`push_devices`、`trading_permissions`、`dalton_plugin_disable_overrides`、`dalton_user_sharing`、`dalton_budget_config` / `dalton_budget_task_caps` 等；Home 回迁记录 `home_away` / `home_handbacks`、预算结算账本、转发来源、MCP 描述任务队列与 MCP 连接（阶段一已处理）保留）；不按邮箱删 `dalton_members` / `dalton_roster_pending`；
     - **不删除 `users` 行**；私有内容在本步之前的 `purge_sandboxes`、`purge_checkpoints` 与本步追加的内容表删除中处理（§11.3），保留内容（§11.1）留在匿名占位账号名下；
     - 原地匿名化 `users` 行（清空 `email`、`name`、`avatar_url`、`timezone`、`locale`、`last_login_at`、`computer_choice`，置 `auth_provider = 'purged'`、`onboarding_completed = FALSE`、`byok_enabled = FALSE`、`personalization_completed = FALSE`），同事务带代际与租约围栏推进至 **`purge_storage`**（§11.4），完成后再进入 **`purge_auth`**。
3. **`purge_auth`（认证侧注销 + 持续按 UUID 拒绝）**：
   - 在 `dalton_supabase_sync:<uid>` 咨询锁下，若为 `supabase` 模式直接调用 `DELETE /auth/v1/admin/users/{uid}`（返回 `200/204/404` 均视为成功；`local` 模式免外部调用），成功后在同事务原子置 `supabase_synced = TRUE, phase = 'purged', step = 'done', settled_at = clock_timestamp()`，驱逐缓存并广播 `dalton:user_roles:changed`；
   - 认证侧删除门禁对 `phase = 'purged'` 按 **UUID** 持续拒绝（旧 UUID 即使持有阶段一封禁失败期间签发的旧 JWT 也无法通过），而按 **邮箱** 的入册与同步检查仅拦截未清理阶段（同邮箱的新 UUID 仍可正常加入名册并登录）。

---

## 7. 接口与网页端交互设计

- **`GET /api/v1/dalton/members`（挂 `AdminSessionUserId`）**：新增返回 `removed_members: list[DaltonRemovedMemberItem]`（仅含 `phase IN ('transferring', 'sealed', 'trashed', 'purging')` 的记录）与 `internal_transfer_enabled: bool`（Step 3 为 `False`，Step 4 置 `True`）。
- **`POST /api/v1/dalton/members/{user_id}/remove`**：请求体 `{"keep_data": bool}`，执行阶段一同步切断事务并返回 `DaltonRemovedMemberItem`。
- **`POST /api/v1/dalton/members/{user_id}/restore`**：承接 `trashed`（30 天内撤回）与 `sealed`（外部成员解封），返回恢复后的 `DaltonMemberItem`。
- **网页端（`DaltonMembersCard.tsx` + `MemberRemoveDialog.tsx`）**：行尾提供「删除」按钮（自身、唯一管理员、凭据持有人置灰）；普通确认弹窗清晰说明所选方式后果（外部成员可选「保留数据：原地封存并暂停自动任务」或「不保留数据：进 30 天回收站」；内部成员在 Step 3 仅显示「不保留数据」，Step 4 开放「保留数据：工作区、对话、任务、云盘、监控与覆盖单元转交当前管理员名下」）；卡片下方折叠展示回收站（含剩余天数与「撤回删除」）与已封存外部成员（「恢复成员」）。

---

## 8. 分离原则与上游 `DALTON-HOOK` 清单

- **形态、能力与认证边界**：部署形态统一使用 `src.dalton.profile` 的 `resolve_profile()` 与 `is_core_profile()`（`src/dalton/profile.py:37,118`）；管理端鉴权沿用 `AdminSessionUserId`（`src/dalton/deployment_credentials/auth.py:136`）并在 `src/dalton/capabilities.py:2630` 登记 `CORE_CAPABILITY` 哨兵；认证差异收敛在 `get_dalton_auth_mode()` 适配层。
- **上游文件钩子清单（统一使用 `DALTON-HOOK(member-removal)` 并登记至 `scripts/dalton/check_hooks.sh`；`web/src/locales/settings/{zh-CN,en-US}.json` 沿用 `scripts/dalton/check_hooks.sh:753,814-815` 现有 `AUDIT_EXEMPT_FILES` 豁免）**：

| 序号 | 上游文件（一文件一行） | 挂载函数与位置 | 钩子职责 |
|---|---|---|---|
| 1 | `src/server/utils/api.py` | `admit_caller()`（`:134` 早退前）与 `get_user_id_any_state()`（`:176` 服务令牌返回前） | 拦截所有普通路由、独立部署、PAT/CLI/LiveFS 及带服务令牌访问 `AnyStateUserId` 路由的已删/封存用户。 |
| 2 | `src/server/app/users.py` | `sync_user()`（`:159`） | 拦截命中删除账本的账号在 `/api/v1/auth/sync` 重建或补种角色。 |
| 3 | `src/server/services/account.py` | `serves_public_links()`（`:345`，阶段判断 `:371`） | 属主处于 `sealed | trashed | purging` 时返回 `False`，关闭公开会话、文件与访客产物链接。 |
| 4 | `src/server/services/share_audience.py` | `admits_member()`（`:137`） | 同时校验 `viewer_id` 与 `owner_id` 均未命中删除账本（覆盖 Dalton 5s 缓存分支与平台成员分支）。 |
| 5 | `src/server/preview_proxy/artifacts.py` | `_owner_file()`（`:229`）、`_workspace_member_file()`（`:256`）、`_member_file()`（`:329`） | 用工作区当前属主 `w.user_id` 与访问者校验删除账本门禁，读对象字节保留文件行自身的 `stored.user_id`（`:447`）。 |
| 6 | `src/server/database/automation.py` | `claim_due_automations()`（`:1182`） | 认领到期自动任务时过滤命中删除账本的用户。 |
| 7 | `src/server/services/automation_executor.py` | `AutomationExecutor.execute()`（`:1338`，复验点 `:1438`） | 已认领自动任务开跑前复验用户未命中删除账本。 |
| 8 | `src/server/services/report_back/notify_turn.py` | `post_notification_turn()`（`:640`） | 后台唤醒、子任务回报与命令通知开新轮次前校验用户未命中删除账本。 |
| 9 | `src/server/app/lifespan.py` | `lifespan()`（`:1121`） | 启动与优雅关闭 `MemberRemovalWorker` 后台循环。 |
| 10 | `src/server/services/drive/service.py`（Step 4e） | `reach()`（`:135`）、`spaces()`（`:159`） | 放行管理员读写过户至其名下的 `kind = 'team'` 云盘空间。 |
| 11 | `src/server/app/drive_mount.py`（Step 4） | `list_spaces()`（`:255`） | 按 `space_id` 将转交的 `kind = 'team'` 云盘空间暴露进沙箱 `/spaces` 挂载列表。 |

---

## 9. 分步实施计划（每步约 1 小时、10 个文件以内）

`Step 1a` 与 `Step 1b` 空账本上线行为不变，在任何删除行写入前合入；`Step 2a–2d` 全部合齐后再合入 `Step 3` 开放界面；`Step 4a–4g` 最后合入（私有内容删除与内部成员数据过户，§11）：

| 步骤 | 交付范围与前置关系 | 修改 / 新增文件清单（逐文件列出，均 ≤ 10 个） | 验收方法与测试命令 |
|---|---|---|---|
| **Step 1a**<br/>迁移 `d075` 与登录 / JWT / `admit_caller` 门禁 | 建 `dalton_member_removals` 表并解除 `dalton_bootstrap_state` 外键（含安全降级检查）；打通本地登录/刷新/复验（仅按账本拒绝）、Supabase JWT + 60s 名册缓存栅栏、已连聊天 SSE 与行情 WS 复验断流、`admit_caller` 早退前拦截与 `get_user_id_any_state` 服务令牌分支。空账本上线行为不变。 | 1. `src/dalton/migrations/versions/d075_member_removals.py`（新）<br/>2. `src/dalton/database/member_removals.py`（新）<br/>3. `src/dalton/services/member_removal_state.py`（新）<br/>4. `src/dalton/auth/__init__.py`<br/>5. `src/dalton/auth/sessions.py`<br/>6. `src/dalton/auth/dispatch.py`<br/>7. `src/dalton/invites.py`<br/>8. `src/server/utils/api.py`<br/>9. `scripts/dalton/check_hooks.sh`<br/>10. `tests/unit/dalton/test_member_removal_auth_gates.py`（新） | 验证空库升级与降级检查、空账本下无角色行本地登录保持原行为、写入账本行后双 worker 漏广播仍拒绝本地重登/刷新/JWT/服务令牌 `/users/me`、已连接聊天 SSE 与行情 WS 自动断开。<br/>命令：`uv run pytest tests/unit/dalton/test_member_removal_auth_gates.py -v --tb=short && bash scripts/dalton/check_hooks.sh --strict` |
| **Step 1b**<br/>渠道、监控、分享、附件与调度钩子 | 打通渠道两个解析函数（`_resolve_internal_user_id`、`_resolve_optional_internal_user_id`）、公开监控版本文件 `serve_public_monitor_file` 与实时数据、监控与共享文档权限、公开链接与组织分享 `admits_member`、产物代理（工作区属主门禁 + 文件行属主读字节）、聊天附件 relay 真实属主校验及调度认领钩子。空账本上线行为不变。 | 1. `src/dalton/app/channels_router.py`<br/>2. `src/dalton/monitors/permissions.py`<br/>3. `src/dalton/monitors/service.py`<br/>4. `src/dalton/monitors/shared_documents.py`<br/>5. `src/dalton/services/chat_uploads.py`<br/>6. `src/server/services/account.py`<br/>7. `src/server/services/share_audience.py`<br/>8. `src/server/preview_proxy/artifacts.py`<br/>9. `src/server/database/automation.py`<br/>10. `tests/unit/dalton/test_member_removal_resource_gates.py`（新） | 用删除前已签发的链接校验：封存/回收站后访问监控版本文件 URL、公开 JSON、组织分享、产物 grant、附件 relay、`POST /channels/internal/session/command` 全部拒绝，且 `claim_due_automations` 跳过账本用户。<br/>命令：`uv run pytest tests/unit/dalton/test_member_removal_resource_gates.py -v --tb=short && bash scripts/dalton/check_hooks.sh --strict` |
| **Step 2a**<br/>阶段一同步切断事务 | 实现阶段一单事务：锁内复验执行人管理员资格、防锁死 409、渠道与微信解绑、对齐 `execution → lock_user_automations → automation` 锁序暂停个人任务并存快照、自有与共享电脑按成员吊销数据令牌、清除个人连接与密钥（含 `_finalize_connection` 锁内账本复验）、阻止 `/auth/sync` 与名册导入写回。 | 1. `src/dalton/services/member_removal_phase1.py`（新）<br/>2. `src/dalton/auth/roles.py`<br/>3. `src/dalton/auth/bootstrap.py`<br/>4. `src/dalton/services/user_integrations_oauth.py`<br/>5. `src/dalton/mcp_gateway/oauth.py`<br/>6. `src/server/app/users.py`<br/>7. `src/server/database/computer_data_tokens.py`<br/>8. `tests/unit/dalton/test_member_removal_phase1.py`（新） | 真实库双事务并发验证：管理员 A/B 互删串行拒绝后者、与受管任务交接分支 `begin_execution_if_not_deleted`（`FOR UPDATE OF e → automations`）并发无死锁、在途个人 OAuth 回调最终写入被拒、共享电脑数据令牌按成员记录撤销、异常整体回滚。<br/>命令：`uv run pytest tests/unit/dalton/test_member_removal_phase1.py -v --tb=short && bash scripts/dalton/check_hooks.sh --strict` |
| **Step 2b**<br/>停稳核验与代际租约 Worker | 实现无开始时间过滤的 `stop_removed_member_work`（取消全部未结束轮次/子任务/命令）、`attempt_gen` 代际认领/续租/回写 `MemberRemovalWorker`、独立事务覆盖单元解绑、Supabase 封禁/解封状态收敛、执行器与通知轮次门禁，并在 `setup.py` `lifespan` 挂载。 | 1. `src/dalton/services/member_runtime_stop.py`（新）<br/>2. `src/dalton/services/member_removal_worker.py`（新）<br/>3. `src/dalton/auth/supabase_admin.py`（新）<br/>4. `src/dalton/database/coverage_units.py`<br/>5. `src/server/services/automation_executor.py`<br/>6. `src/server/services/report_back/notify_turn.py`<br/>7. `src/server/app/setup.py`<br/>8. `tests/unit/dalton/test_member_removal_worker.py`（新） | 验证删除事务开始后提交前刚获准的轮次同样被取消、失租旧 worker 被 `attempt_gen` 拦截、覆盖单元独立事务解绑并改指管理员满足 `NOT NULL`、Supabase 超时自动退避重试且仅认领已支持 `mode`。<br/>命令：`uv run pytest tests/unit/dalton/test_member_removal_worker.py -v --tb=short && bash scripts/dalton/check_hooks.sh --strict` |
| **Step 2c**<br/>撤回与外部解封恢复 | 实现互斥撤回与外部解封（`attempt_gen + 1` 清空旧租约并置 `runtime_stopped = TRUE`）、写回角色名册、持久待办 `coverage_restored` 恢复覆盖绑定、通过 `decide_effective_state` 与 `calculate_first_run` 恢复原启停意图并重算未来触发，以及邀请撞封存邮箱提示。 | 1. `src/dalton/services/member_restore.py`（新）<br/>2. `src/dalton/services/member_removal_worker.py`<br/>3. `src/dalton/invites.py`<br/>4. `tests/unit/dalton/test_member_restore.py`（新） | 验证远端封禁超时期间仍可立即撤回、撤回递增代际废止旧 worker 续租与回写、撤回提交后模拟崩溃重启仍由 worker 完成覆盖绑定恢复、任务恢复原启停且跳过封存期历史计划。<br/>命令：`uv run pytest tests/unit/dalton/test_member_restore.py -v --tb=short` |
| **Step 2d**<br/>30 天到期清理（身份与个人配置） | （已上线；到期清理的步骤顺序与内容删除已被 §11 取代，以 §11.3 为准。）实现完整租约接管的到期认领与三步状态机（`purge_prepare → purge_db → purge_auth → done`）：永久关闭登录（Supabase 注销 / local 删本地凭据与会话，且认证门禁按 UUID 持续拒绝 `purged` 而放行同邮箱新 UUID）、删除个人凭据/集成/渠道身份与绑定/个人设置并原地匿名化 `users`；对话、文件、工作区等内容原地保留，私有内容删除随 Step 4 一起设计。 | 1. `src/dalton/services/member_purge.py`（新）<br/>2. `src/dalton/database/member_purge_sql.py`（新）<br/>3. `src/dalton/database/member_removals.py`<br/>4. `src/dalton/auth/sessions.py`<br/>5. `src/dalton/services/member_removal_worker.py`<br/>6. `tests/unit/dalton/test_member_purge.py`（新）<br/>7. `tests/integration/dalton/test_member_purge_db.py`（新） | 在真实迁移库与单测中验证：撤回与到期在边界时间互斥、到期后个人凭据/集成/渠道身份绑定/个人设置被清且 `users` 匿名化、旧 UUID（含旧 JWT）持续被拒而同邮箱新 UUID 可正常入册、线程/工作区/附件/投递与入站账本/检查点/电脑/文件块全部原地保留、外部注销失败可重试收敛至 `purged`。 |
| **Step 3**<br/>管理接口与成员页上线 | 在 `2a–2d` 全部合齐后，暴露 `GET /members` 扩展字段与 `POST .../remove`、`POST .../restore` 接口；上线成员页行尾「删除」按钮、普通后果说明确认弹窗与回收站/已封存恢复区（此时 `internal_transfer_enabled=False`，内部成员仅开放「不保留数据」）。 | 1. `src/dalton/app/router.py`<br/>2. `src/dalton/capabilities.py`<br/>3. `web/src/pages/Settings/utils/daltonApi.ts`<br/>4. `web/src/pages/Settings/panels/dalton/DaltonMembersCard.tsx`<br/>5. `web/src/pages/Settings/panels/dalton/MemberRemoveDialog.tsx`（新）<br/>6. `web/src/locales/settings/zh-CN.json`<br/>7. `web/src/locales/settings/en-US.json`<br/>8. `tests/unit/dalton/test_member_removal_api.py`（新）<br/>9. `web/src/pages/Settings/panels/dalton/__tests__/DaltonMembersCard.test.tsx` | 验证非管理员/PAT/CLI 返 `403`、自删/末位管理员/持有人置灰与 `409`、外部封存与解封闭环、全员 30 天回收站与撤回闭环、前端单测与静态检查全绿。<br/>命令：`uv run pytest tests/unit/dalton/test_member_removal_api.py -v --tb=short && cd web && pnpm test DaltonMembersCard && pnpm typecheck && cd .. && make lint` |
| **Step 4a–4g**<br/>私有内容删除 + 内部成员「保留数据」过户并开放选项 | 拆成多个小步，范围、文件、依赖与验收见 §11.5。4a、4b-1、4b-2（到期清理接入私有内容删除）需在首批回收站记录到期（2027-01-07）前上线，4b0（到期清理整体暂停）最先上线，4b-1 / 4b-2 一起上线时撤掉暂停；4c–4f 实现 `transfer_to_admin`；4g 置 `internal_transfer_enabled=True` 开放前端选项。 | 见 §11.5 各小步。 | 见 §11.5 各小步。 |

---

## 10. 已知边界

- **行情令牌逐台撤销期间持有租约**：可选的行情令牌撤销在必做待办之后逐台执行并逐台续租，期间其他 worker 无法认领该行，某项必做待办的重试可能因此推迟到本轮令牌撤销结束（通常数分钟）；令牌撤销另有 `DataTokenSweeper` 兜底。

- **阶段一二次扫描跳过被临时锁住的执行**：二次扫描用 `SKIP LOCKED`，恰被执行器心跳锁住的那条 `pending` 执行可能仍会开始一次；第 2b 步后台停稳步骤会停止该成员在途的运行（等待锁会与受管任务交接分支死锁，故不采用）。

按生产实际（团队十余人、删除操作低频且仅管理员可执行），以下低频竞态与基础设施固有行为直接沿用既有机制，省去额外定制规则：

1. **撤回后成员原有未过期凭据恢复可用**：管理员在 30 天内撤回删除或恢复外部封存成员后，该成员原有的未过期 Supabase 会话（若快速撤回发生在云端封禁生效前）及平台 PAT 自动恢复可用；成员身份本已正式恢复，属于正常预期行为。
2. **已订阅状态流断线前的元数据事件**：删除提交前已订阅工作区状态（`src/server/app/workspaces.py:457`）或电脑状态（`src/server/app/computers.py:1037`）SSE 推送的客户端，在连接断开前仍可能收到运行态变化事件（仅含状态枚举，无对话或文件内容）。
3. **撤回瞬间已在途的沙箱停机调用**：管理员撤回删除时，账本递增代际并置 `runtime_stopped = TRUE` 已阻止后续停机认领；若旧 worker 在撤回前瞬间刚向沙箱发出尚未返回的 `stop_computer` 请求，可能将该成员刚重开的电脑停掉，下次发消息或使用时自动重新启动。
4. **外部直连预览与短效对象预签名链接**：供应商直接面向浏览器透传的预览链接（`src/server/services/preview_capabilities.py:395`）与云盘大文件 300 秒预签名直下链接（`src/server/services/drive/__init__.py:326`）在其自身有效期内继续可用，随有效期届满或容器停机自然失效。
5. **合规出版物保留、私有模型回退与物理备份轮转**：受防篡改触发器（`d003` / `d005`）保护的正式出版物与知识裁决在到期清理时保留历史署名作为团队合规档案；过户工作区曾绑定的原成员私有模型（BYOK）在下次运行时自动沿既有回退链切回团队模型目录；数据库定时备份与 WAL（Write-Ahead Logging，预写式日志）归档按既有运维保留周期自然过期。
6. **跨进程失效广播丢失时的短缓存窗口**：漏收失效广播的进程在缓存有效期（约 5 秒）内仍可能放行命中进程内缓存的请求（如 Supabase JWT、`admit_caller` 或服务令牌调用）；缓存到期后或任何持数据库连接的事务路径（本地重登、刷新、会话复验）会立即按 PostgreSQL 账本拒绝。
7. **撤回解封与随即再次删除并发时的远端封禁收敛**：若旧撤回待办在检查之后、远端解封生效之前恰有同一成员的新一轮删除提交，远端账号可能短暂处于解封状态，随后由新一轮删除的 Supabase 封禁待办自动收敛回封禁态（应用侧 PostgreSQL 账本门禁仍即时生效）。
8. **连续删撤回后的覆盖单元重新绑定**：旧一轮撤回待办被新一轮删除标记为完成后，若管理员再次撤回第二次删除，第一轮删除时解绑的覆盖单元由管理员手动重新绑定。
9. **到期清理分两部分**：Step 2d 永久关闭登录（认证门禁持续按 UUID 拒绝已清理账号，同邮箱新 UUID 仍可正常入册）、删除个人凭据与个人配置、并将账号原地匿名化；私有内容删除由 Step 4b 接入同一状态机（§11）。投递与入站账本、计量审计与合规出版物保留在匿名占位账号名下。

---

## 11. Step 4 补充：私有内容删除（与过户共用一套删除步骤）

本节补齐 Step 2d 留下的内容删除（§6.2、§10 第 9 条），并把 §9 的 Step 4 拆成可单独审查、单独合并的小步（11.5）。删除逻辑只写一份：4a 的「删除计划」与 4b 的「删除执行」。「不保留数据」的到期清理和「保留数据」的过户收尾都调用它，两者的区别只在计划的范围（11.2）。用户已定的 D1–D5 见 11.6，下文按已定结论写。

### 11.1 范围：哪些算私有内容，哪些保留

口径沿用 §3.2 第 5 行，并按现有代码核对了归属列。下文 `uid` 指被删成员，`label` 指 `store_label(uid)`（`src/harness/agent/wire.py:35`）。

**线程归属按鉴权实际使用的口径判断，分两类**：
- 普通工作区（不在 `shared_workspaces` 里）：`COALESCE(t.user_id, w.user_id)`（`get_thread_auth_meta`，`src/server/database/conversation/threads_read.py:965` 起）。新线程总会写入发起人 `t.user_id`（`src/server/app/threads/create.py:157` 起），所以同事在成员工作区里建的线程归同事，成员在同事工作区里建的线程归成员。
- 共享工作区：发起人记在 `created_by`（`migrations/versions/141_shared_workspaces.py`），私有与否看 `workspace_shared_at`（`146`）。`t.user_id` 可能是成员、托管账号（holder）或空（`d020` 回填为工作区属主），不作为归属依据。

**保留工作区 `W_keep`**：成员自有工作区里含合规出版物的那些（`src/dalton/database/publications.py:535` `has_published_reports`）。按 D2(a)，`W_keep` 整个排除在删除之外：不进 `W_del`；其中的线程不进 `T_del`；它的工作区记忆命名空间不进待删命名空间清单；绑定它的个人自动任务（`automations.workspace_id`，`migrations/versions/001_initial_schema.py:432`）不进待删任务清单；它所在的电脑保留。三份清单都在 `purge_prepare` 冻结进计划（11.4），后续各步只按清单删除。

**私有内容（删除对象）**

| 编号 | 内容 | 识别方式（真实表与列） |
|---|---|---|
| P1 | 成员自有工作区（含 Home） | `W_del = { workspaces.user_id = uid } − W_keep`，包括 Home（`get_home_workspace_id(uid)`）与 Home 替身。 |
| P2 | 成员拥有的私有线程 | `T_del` 为两部分之和：普通工作区里 `COALESCE(t.user_id, w.user_id) = uid AND t.workspace_id ∉ W_keep` 的线程（自有工作区里的、成员在同事工作区里建的）；共享工作区里 `created_by = uid AND workspace_shared_at IS NULL` 的私有线程（`migrations/versions/146_shared_workspace_thread_visibility.py`）。 |
| P3 | 个人记忆、工作区记忆、旧备忘录 | `store` 表（`migrations/versions/001_initial_schema.py:535`）里 `prefix = label` 或以 `label.` 开头的命名空间，排除 `W_keep` 各工作区的 `label.workspaces.<store_label(ws)>.memory`；冻结为待删前缀清单。包括：`(label, "memory")`、`(label, "workspaces", <ws>, "memory")`（`src/harness/agent/backends/langgraph_store.py:177-182`）、旧备忘录 `(label, "memos")`（`src/server/services/drive/former_memos.py:89-91`，原件键在行内 `binary_ref.key`）。 |
| P4 | 个人云盘 | `drive_spaces.kind = 'personal' AND user_id = uid`，冻结为 `space_id` 清单，级联条目、内容与版本（§3.1）。 |
| P5 | 成员的附件、聊天上传、转录与渠道截图 | `chat_attachments.user_id = uid`；`dalton_chat_file_uploads.user_id = uid`；`dalton_transcription_jobs.created_by_user_id = uid`；以及 `T_del` 线程里记录的附件历史与 `chart_snapshots`。这些行和对象在 `purge_storage` 里按 11.4 复验后一起删。 |
| P6 | 成员自有电脑与云沙箱 | `computers.user_id = uid AND status <> 'deleted'`，处理方式见 11.3 `purge_sandboxes`。 |
| P7 | 个人自动任务、自选股、日计划 | `automations.user_id = uid AND scope <> 'company'` 且 `workspace_id` 不属于 `W_keep` 的任务，冻结为 `automation_id` 清单（级联执行记录）；以及 §3.2 第 8 行列出的到期删除表（自选股全表、`dalton_watchlist_*`、`dalton_earnings_calendar_mirror`、`dalton_daily_plans`）。 |

**保留内容**

- 已分享的线程（`workspace_shared_at IS NOT NULL`），包括成员发起的、以及成员已被移出共享工作区但线程仍是已分享状态的。
- 同事拥有的线程，包括建在成员工作区里的：工作区墓碑化后，线程属主仍可按 `get_thread_auth_meta` 的条件读取。
- `W_keep` 整个工作区（D2(a)），以及合规出版物三张表 `dalton_publish_requests` / `dalton_publications` / `dalton_publication_files`。
- 被任何仍存在的线程、工作区或他人记录引用的对象（判定见 11.4）。
- 计量、审计与历史署名（§3.2 第 8 行），投递与入站账本（§6.2），团队群聊归档 `dalton_conversation_cards` 系列（按渠道会话归档，没有成员列），公司 / 行业维基入库审计 `dalton_wiki_ingests`（`src/dalton/migrations/versions/d017_wiki_ingests.py`）。
- 内容寻址块 `blobs/<uid>/<sha256>` 不单独点名：引用它的行（`workspace_files`、`thread_transcript_files`、`artifact_version_files`、`drive_contents`）删掉后，由现有 `WorkspaceFileGCService`（`src/server/services/workspace_file_gc.py`）按 `REFERENCED_SQL`（`src/server/database/blob_keys.py:163-176`）复验回收：无引用满 7 天判废、判废满 24 小时删除（`GC_GRACE_DAYS` / `GC_CONDEMNED_GRACE_HOURS`，`blob_keys.py:55-56`），每 6 小时一轮。

### 11.2 与过户的关系

| 管理员的选择 | 私有内容怎么处理 |
|---|---|
| **不保留数据**（`trash_30d`，任意档位） | 30 天内原地隐藏、可撤回（现状不变）。到期后按 11.1 删除 P1–P7；已对团队或外部分享的工作区内容（组织资料库条目、分享链接与产物、监控面板、共享文档）随 `W_del` 一并删除（D1(a)）；`W_keep` 原地保留（D2(a)）。 |
| **保留数据**（内部成员，`transfer_to_admin`） | **过户收尾不删除任何线程**。4d 把普通工作区里 `t.user_id = uid` 的线程改归管理员；共享工作区里 `created_by = uid AND workspace_shared_at IS NULL` 的私有线程改归管理员并保持私有（D3(b)，开门条件见 11.5 的 4d）；自有工作区、自动任务按 §3.3 过户；旧备忘录行与迁出工作区的记忆在 `transfer_store` 改写到管理员前缀（4e）；云盘过户等打开 Drive 时再做（4e 注）。`retire_source_user` 只删除剩下的：P3 个人记忆（D4(a)，工作区记忆已在 `transfer_store` 改写到管理员前缀）、没有内容未过户的空工作区与电脑、P5 中经 11.4 复验后无人引用的行和对象。 |
| **保留数据**（外部成员，`seal_external`） | 原地封存，不删除任何内容（现状不变）。 |

### 11.3 时机：接在 30 天到期清理的状态机里

`dalton_member_removals.step` 的取值约束（`src/dalton/migrations/versions/d075_member_removals.py:93-110`）已经包含 `purge_sandboxes`、`purge_checkpoints`、`purge_storage`，**不需要新迁移**；代码侧把 `PURGE_STEP_ORDER`（`src/dalton/database/member_purge_sql.py:33-38`）改成下面的顺序。§2.1、§6.2 以本节为准：

`purge_prepare → purge_sandboxes → purge_checkpoints → purge_db → purge_storage → purge_auth → done`

各步只处理 `summary_json.content_plan` 里冻结的清单（11.4），清单里的 ID 处理过一次后再处理是空操作，所以中断后整步重做即可收敛，不靠「重新查询剩下的」，也就不会因为中途删了行而丢掉重试目标。

| 步骤 | 做什么 | 收敛条件 |
|---|---|---|
| `purge_prepare` | `runtime_stopped` 或 `coverage_unbound` 仍为 `FALSE` 时，由本步接手完成停稳与覆盖单元解绑（沿用 worker 现有的两段处理，记录行转入 `purging` 后原待办认领已不再选它）；二者都为 `TRUE` 后，在一个事务里算出删除计划（内容见 11.4 第 1 条）写入 `summary_json.content_plan`，同事务带代际围栏推进。 | 计划只在 `content_plan` 不存在时计算。成员从阶段一起被拦在所有入口外，计划冻结后不会再出现他的新内容。 |
| `purge_sandboxes` | 先墓碑化计划里的全部 `W_del`，再逐台处理计划里的电脑（见下方「电脑与 Home 的处理」）。 | 每台电脑的结果写入 `summary_json.sandbox_results[c]`：`retired`、`gone` 或 `kept:<原因>`；只有 `BUSY` 按现有退避重试（`remove_computer` 内部已把 `DEFERRED` 映射为 `BUSY`）。全部电脑都有结果后推进。 |
| `purge_checkpoints` | 对计划里 `T_del` 的每条线程调用 `delete_thread_ending_commands(thread_id, before_delete=lambda conn: pending_work.thread_deleted(thread_id, conn=conn))`（`src/server/services/commands/control.py:367`，与网页删线程同一路径，删线程行与检查点）；随后按计划里冻结的待删前缀清单删 `store` 行（`DELETE FROM store WHERE prefix = ANY(%s)`），`W_keep` 的工作区记忆不在清单里。 | 每 20 条线程续一次租约；已删的线程再删是空操作。 |
| `purge_db` | 现有身份与个人配置清理（§6.2）之外，同一事务里再删：`W_del` 的 `workspace_files` 行（让块进入回收）、`W_del` 的 `share_links`（级联产物、评论、监控面板、共享文档、组织资料库条目，D1(a)）、计划里的 P4 云盘空间、P7 任务 ID 与 §3.2 第 8 行的按用户删除表。附件、聊天上传、转录三张表的行**留到 `purge_storage`**，与对象一起按复验结果删。 | 单事务，末尾带代际围栏推进；围栏失败整体回滚，含新写入的成员行。 |
| `purge_storage` | 按 11.4 复验并删除对象与对应行。 | 见 11.4。 |
| `purge_auth` | 不变（§6.2 第 3 条）。 | 不变。 |

**电脑与 Home 的处理（`purge_sandboxes`）**。`WorkspaceManager.removal_refusal`（`src/server/services/workspace_manager.py:807-864`）遇到 Home 返回 `HAS_WORKSPACES`、遇到有出版物的工作区返回 `PUBLISHED_REPORTS`，主电脑返回 `PRIMARY` / `ONLY_COMPUTER`（`removal_held` / `removal_refused`，`src/server/services/computer_manager/_retirement.py:113-138`），这些都是永久拒绝。所以本步先把工作区处理干净，再让电脑走现有的移除路径：

1. 直接遍历计划里冻结的 `W_del`（含 Home、Home 替身，以及没挂电脑、`computer_id` 为空的 Home），对每个工作区调用数据库层的 `src.server.database.workspace.delete_workspace(ws_id, bound_to=<它的 computer_id，为空时不传>, keep_folder=<所在电脑是成员自带的 SSH 机器>)`（`src/server/database/workspace.py:2116`）墓碑化；已是墓碑的返回 `False`，视为完成。这一层不拒绝 Home；运行态在阶段一已停稳，不需要 `WorkspaceManager.delete_workspace` 的最后一次镜像备份；也避开它在墓碑后立即清理聊天上传（`workspace_manager.py:784-795`）的动作，上传对象统一交给 11.4 复验。
2. 然后逐台处理计划里的电脑 `c`。`c` 上还有 `W_keep` 的工作区：电脑保留（保持停机），结果记 `kept:published_reports`，处理下一台。这台电脑上已墓碑化的工作区目录带 `folder_cleanup_pending` 标记，现有目录清理只处理运行中的电脑（`workspace.py:2240` 起），所以目录留在停机的沙箱磁盘上、不对外可达，等这台电脑下次运行时由现有清理删除。
3. `c` 上已没有存活工作区：若 `c.is_primary`，先用一条 SQL 在独立事务里取消主电脑标记并**提交**（`UPDATE computers SET is_primary = FALSE WHERE computer_id = %s AND user_id = %s AND status <> 'deleted'`，账号已停用，不再需要主电脑）；`remove_computer_for_owner` 会重新读电脑行，标记未提交时会得到 `ONLY_COMPUTER`。提交后再调用 `WorkspaceManager.remove_computer_for_owner(c, named=(), delete_files=False, remove_key=True)`（`workspace_manager.py:949`）：云沙箱销毁，SSH 机器撤掉部署方公钥、文件留给机器主人。返回成功记 `retired`；电脑已不存在（`ValueError`）记 `gone`；`ComputerRemovalRefused` 的 `BUSY` 抛出走退避重试，其他拒绝原因记 `kept:<code>` 并继续。

**多进程、重试与中断**：全部复用现有机制。认领用 `claim_expired_trashed_member_removal`（`member_purge_sql.py:47`，到期回收站记录）与 `claim_due_purging_member_removal`（同文件 `:100`，已在 `purging` 的记录），`attempt_gen + 1` 接管过期租约；每步推进用 `advance_member_purge_step`（`:149`）校验 `attempt_gen`、`phase='purging'`、`step` 与未过期租约；失败走 `record_member_removal_failure`（`src/dalton/database/member_removals.py:823`）指数退避（15 秒到 1 小时），下次从同一步重做。应用库内的删除与步骤推进同事务提交；沙箱、检查点库与对象存储是单向幂等操作。`phase='purging'` 后撤回返回 409（§6.1）。

**过户收尾（`retire_source_user`）**：过户的步骤 `stop_and_backup → copy_ws_blobs → transfer_db → transfer_store → retire_source_user` 不变。`retire_source_user` 开头用 4a 的同一函数算出过户版计划（`T_del` 为空；`W_del` 为过户后仍属 `uid` 的空工作区、Home 替身与电脑；P3；P5 全部候选），只在 `content_plan` 不存在时计算并带代际围栏写入，之后按上表的 `purge_sandboxes`、`purge_checkpoints`（只删 `store`）、`purge_storage` 同一组函数处理，全部完成后删 `users` 行（§3.3）。重试时沿用已写入的计划，不重新查询。

**聊天上传定时清理遵守同一保留判定**：现有清理 `claim_cleanup_batch`（`src/dalton/database/chat_uploads.py:920`，墓碑工作区分支在 `:963` 起）会认领墓碑工作区里的全部上传行，置为 `aborted` 并删对象（`src/dalton/services/chat_uploads.py:1486` 起），早于 `purge_storage` 的复验。4b-1 在这个分支加一个条件：墓碑工作区里仍可读的线程（`t.user_id` 非空且不等于工作区属主，即 `get_thread_auth_meta` 在墓碑后仍放行的那类）引用该 `upload_id` 时不认领；「引用」按回放实际读取的来源判断，与 §11.4 复验共用同一个查找函数：`conversation_queries.metadata->'attachments'`，以及运行中补发消息写入回放的附件（`steering_delivered`，可能只出现在 `turn_slices` 或历史回放归档里；回放读取见 `src/dalton/share_media.py:2032` 起）。4b-1 的验收用补发的大附件再跑一次墓碑化后清理。普通删除工作区的行为不变（这类线程只在同事建在别人工作区时出现）。

**公开链接门禁**：`serves_public_links`（`src/server/services/account.py:345`，阶段判断在 `:371`）现在只拒绝 `sealed | trashed | purging`，漏了 `purged` 与 `transferring`。4b-2 把两者都加入，与通用撤权查询（`UUID_BLOCKING_PHASES`，`src/dalton/database/member_removals.py:23-29`）一致。

**删除弹窗文案**（lead 12-09 定）：Step 3 已上线的删除弹窗写的是「到期后内容原地保留」。4b-2 上线后到期会删除私有内容，所以 4b-2 同时改两份语言文件里的这段文案，写明「到期后删除该成员的私有内容；需要保留请选择保留数据」。

**排期末尾（lead 12-09 定，不在本轮）**：复验与删除之间同事用同一源键新建转录的并发；私有线程里的回复图片与外置 widget 数据纳入候选；检查点分库删除失败的重试、SSH 机器先墓碑化再撤公钥的重试。

### 11.4 对象存储：只删无人引用的对象

1. **计划（写入 `summary_json.content_plan`）**：`W_del`、`W_keep`、`T_del` 的 ID 清单；电脑清单；P3 待删 `store` 前缀清单（已排除 `W_keep` 的工作区记忆）；P4 云盘 `space_id` 清单；P7 `automation_id` 清单（已排除绑定 `W_keep` 的）；以及候选对象 `[{role, key, row}]`（`row` 是持有该键的记录 ID，没有记录的为空）：
   - `chat_attachments.object_key`（`user_id = uid`，主桶 `main`）；
   - `T_del` 线程 `conversation_queries.metadata->'attachments'` 与回放里补发消息附件（`steering_delivered`，同 §11.3 的查找函数）里的附件键与 `upload_id`：普通附件发送满 7 天后 `chat_attachments` 行会被现有清理删掉、对象留给历史读取（`SENT_RETENTION`，`src/server/services/chat_attachments.py:88`），这时历史是唯一的线索；
   - `dalton_chat_file_uploads.object_key` 与 `upload_id`（`user_id = uid`，聊天上传桶 `chat_upload`；大附件的历史只存 `upload_id`，读取与冷恢复依赖这一行，`src/dalton/services/chat_uploads.py:1686` 起）；
   - `dalton_transcription_jobs.source_object_key` 与 `result_object_key`（`created_by_user_id = uid`，转录桶 `asr`）；
   - `T_del` 线程回复 `conversation_responses.metadata->'chart_snapshots'` 里的截图键（`chat_upload` 桶）；
   - `(label, "memos")` 行里的 `binary_ref.key`（`main` 桶）。

   提取逻辑复用 `src/dalton/storage_refs.py` 里 `enumerate_snapshot_refs` 的同名来源（第 7 项备忘录 `:3220`，第 13–17 项 `:3496`、`:3529`、`:3566`、`:3599`、`:3721`；附件键解析 `extract_attachment_object_key` `:2526`），抽成按用户或线程清单过滤的函数。第 16 项现有查询只读 `source_object_key`，4a 补上 `result_object_key`。
2. **引用复验（`purge_storage`，在 `purge_db` 提交之后）**：对每个候选，检查**删除后仍存在的全部数据**里是否还有引用，不限于成员参与过的共享工作区：
   - 全部仍存在的线程（含过户后的自有工作区、已分享线程、成员被移出后仍已分享的线程、同事的线程）里 `conversation_queries` 的附件历史（按键或 `upload_id` 匹配）与 `conversation_responses` 的 `chart_snapshots`；
   - 不在本计划里的 `chat_attachments`、`dalton_chat_file_uploads`、`dalton_transcription_jobs` 行（他人的行）；本计划里的转录任务，其 `thread_id` 指向仍存在的线程，或 `thread_id = ''` 且 `workspace_id` 仍是存活工作区时，也算有引用；
   - `store` 里前缀不是 `label` 的备忘录行。

   一次只读事务扫描一遍上述来源，得到「仍被引用的键与 `upload_id`」集合，再与候选求差。规模是单个成员一次清理，扫描全部对话元数据可以接受。
3. **删除**：无引用的候选，先删对象，再删持有它的计划内记录（附件、上传、转录行）；有引用的候选对象与记录都保留。按桶调用现有函数：主桶 `src/utils/storage/__init__.py` 导出的 `delete_object`（启用存储时是 `s3_compatible.py:232`，未启用时是 `:164` 的桩函数，恒返回 `False`，此时该桶视为无对象可删）；聊天上传 `src/dalton/chat_upload_storage.py:409` `delete_object`；转录 `src/dalton/transcription_storage.py:312` `delete_object`；渠道截图 `src/dalton/channel_snapshot_storage.py:273` `delete_snapshot_object`（聊天上传的删除函数会拒绝截图键）。S3 删除不存在的键也返回成功，所以整步可重复执行。
4. **失败与重试**：任一键删除返回 `False`（桶已配置时）或抛错，本步记失败并按现有退避重试；重试时对整个候选清单重新复验、重新删除，候选清单来自已冻结的计划，不会因为记录已删而丢键。每 50 个键续一次租约。完成后推进，并把计数写入 `summary_json.purge_storage_stats`。
5. **内容寻址块**：交给 `WorkspaceFileGCService`（见 11.1 保留内容最后一条）。

### 11.5 开发小步（替换 §9 的 Step 4 行）

**依赖**：`4a → 4b-1 → 4b-2`；`4a → 4f`；`4b-2 → 4f`；`4c → 4d → 4e → 4f → 4g`。4a、4b 与 4c–4e 可以并行开发。4b0 最先上线（独立于其他小步）。

**4b-1 与 4b-2 一起合并上线**（生产部署脚本先排空、再整体替换唯一的后端容器，新旧进程不会同时运行；部署后确认只剩新版后端在运行，再撤 4b0 恢复到期认领）：两步分开开发、分开审查，但合进同一条集成分支，跑一次基线，一起部署。4b-1 单独上线时，到期记录会删掉线程后直通 `purge_db`、`purge_storage` 写成 `purged`，之后 4b-2 不会再认领它，私有内容会漏删。

**时限与上线顺序**（lead 12-09 定，取代原 D5 的应急写法）：首批回收站记录最早 2027-01-07 到期。**4b0 最先合并部署**（不等 4b-2 是否赶得上）：它让到期清理整体暂停——既不认领新的到期回收站记录，也不推进已在 `purging` 的记录。这样任何一次部署回滚都会落到带暂停的版本上，旧流程不会把记录写成 `purged` 而漏删内容；到期成员只是在回收站多停留，仍被拦在所有入口外。4a、4b-1、4b-2 一起上线时撤掉暂停；之后的回滚目标只能是含完整 4b-1 / 4b-2 的版本或带暂停的版本。

| 步骤 | 交付范围 | 文件（已核对现有文件；标「新」的为新建） | 验收 |
|---|---|---|---|
| **4b0** 最先上线：到期清理整体暂停 | `claim_next_member_purge` 不认领新的到期回收站记录，也不推进已在 `purging` 的记录（`member_purge.py` 里`claim_next_member_purge` 直接返回「没有可认领」，到期认领与续跑认领都不调用）。到期记录留在 `trashed`，成员仍被拦在所有入口外。随一次完整部署替换全部后端进程，不留旧版 worker。 | 1. `src/dalton/services/member_purge.py`<br/>2. `tests/unit/dalton/test_member_purge.py` | 单测：到期的 `trashed` 记录不被认领、已在 `purging` 的记录也不推进。部署后核对 `dalton_member_removals` 无新进入 `purging` 的行。 |
| **4a** 删除计划（只读） | 按 11.1、11.4 计算 `W_keep`、`W_del`、`T_del`、电脑清单、P3 前缀 / P4 空间 / P7 任务清单与候选对象（含转录 `result_object_key` 与 `T_del` 附件历史）；从 `storage_refs.py` 抽出按用户 / 线程过滤的提取函数；引用复验函数（扫描全部仍存在的数据）。不接入状态机。 | 1. `src/dalton/services/member_content_purge.py`（新）<br/>2. `src/dalton/database/member_content_sql.py`（新）<br/>3. `src/dalton/storage_refs.py`<br/>4. `tests/unit/dalton/test_member_content_plan.py`（新）<br/>5. `tests/integration/dalton/test_member_content_plan_db.py`（新） | 真实库造一名成员：自有工作区 + Home + 含出版物的工作区 + 共享工作区私有 / 已分享线程 + 被移出后仍已分享的线程 + 同事在其工作区建的线程 + 附件（含行已被清理、只剩历史的）+ 大附件 + 转录 + 备忘录。核对：出版物工作区及其线程、工作区记忆前缀、绑定它的个人任务都不在计划里；共享工作区私有线程在 `t.user_id` 为成员、托管账号或空时都按 `created_by` 进入 `T_del`；同事线程与已分享线程不在 `T_del`；被保留线程引用的附件、`upload_id`、转录复验为「有引用」；只在 `T_del` 历史里出现的附件键进入候选。 |
| **4b-1** 状态机与沙箱、线程 | 改 `PURGE_STEP_ORDER`；`purge_prepare` 接手停稳 / 覆盖解绑并冻结计划；`purge_sandboxes`（11.3 电脑与 Home 的处理）；`purge_checkpoints`（线程与冻结的 `store` 前缀）；聊天上传定时清理加保留条件（11.3）。`purge_db`、`purge_storage` 本步先保持原样直通，所以只与 4b-2 一起上线（见上）。 | 1. `src/dalton/services/member_purge.py`<br/>2. `src/dalton/database/member_purge_sql.py`<br/>3. `src/dalton/services/member_content_purge.py`<br/>4. `src/dalton/database/member_content_sql.py`<br/>5. `src/dalton/database/chat_uploads.py`<br/>6. `tests/unit/dalton/test_member_purge.py`<br/>7. `tests/integration/dalton/test_member_purge_db.py` | 单测：只有一台主电脑且挂着 Home 的成员能走完 `purge_sandboxes`（Home 墓碑化、主电脑标记取消、电脑移除）；同机有出版物工作区时其余工作区墓碑化、电脑记 `kept`，该工作区的工作区记忆与绑定它的个人任务仍在；未挂电脑的 Home 被墓碑化；每步中断后重做结果一致；失租 worker 被代际拦截。真实库：`T_del` 线程与检查点、冻结前缀的 `store` 行已删，同事线程与已分享线程仍在；在墓碑化之后、`purge_storage` 之前实跑一轮 `sweep_expired_chat_uploads_once`（`src/dalton/services/chat_uploads.py:4479`），同事保留线程引用的大附件行与对象仍在，只被成员自己线程引用的照常清理。 |
| **4b-2** 内容表与对象存储 | `purge_db` 追加 11.3 所列删除；`purge_storage`（11.4 复验与按桶删除，截图用 `delete_snapshot_object`）；`serves_public_links` 拒绝 `purged` 与 `transferring`；删除弹窗文案改为到期删除私有内容（11.3「删除弹窗文案」）。 | 1. `src/dalton/services/member_purge.py`<br/>2. `src/dalton/database/member_purge_sql.py`<br/>3. `src/dalton/services/member_content_purge.py`<br/>4. `src/server/services/account.py`<br/>5. `web/src/locales/settings/zh-CN.json`<br/>6. `web/src/locales/settings/en-US.json`<br/>7. `tests/unit/dalton/test_member_purge.py`<br/>8. `tests/integration/dalton/test_member_purge_db.py` | 单测：对象删除失败退避后重试成功，重试不丢候选键。隔离环境（真实 Postgres + MinIO）跑完整到期清理：私有附件、上传、转录（源与结果）、截图、备忘录原件已从桶内删除；已分享线程与同事线程引用的对象、出版物工作区的内容仍在；个人云盘与 `W_del` 的 `workspace_files` 已删，块在测试中直接调用 `sweep_blob_garbage` 并把时间推过 7 天 + 24 小时后消失。 |
| **4c** 过户：认领、停稳与块复制 | 新增专用认领函数选取 `phase = 'transferring'` 的记录（现有认领函数 `claim_next_member_removal`，`member_removals.py:577` 起，选不到它），worker 接入；接收人复验；`stop_and_backup`（含离线 SSH 等待重试）与 `copy_ws_blobs`（按 `workspace_file_blobs.byte_len` 调 `store_blob_by_copy`）。 | 1. `src/dalton/services/member_transfer.py`（新）<br/>2. `src/dalton/database/member_transfer_sql.py`（新）<br/>3. `src/dalton/services/member_removal_worker.py`<br/>4. `tests/unit/dalton/test_member_transfer.py`（新） | 只有 `transferring` 记录被新入口认领；打包块按 `byte_len` 完整复制，重复执行不重复复制；接收人被并发删除时中止且源资产不动。 |
| **4d** 过户：`transfer_db` | 工作区（含源 Home 改名）、自动任务、监控面板、共享文档、覆盖单元改绑到管理员（§3.3 第 1–4、6 条）。**线程归属**：① 普通工作区里 `t.user_id = uid` 的线程 `SET user_id = actor`；② 共享工作区里 `created_by = uid AND workspace_shared_at IS NULL` 的私有线程（D3(b)）`SET created_by = actor, user_id = <该工作区的 holder_id>`，让 `COALESCE(t.user_id, w.user_id)` 等于托管账号，详情（`src/server/app/threads/crud.py:306` 起）与回放（`src/server/app/threads/messaging.py:1768` 起）都走共享工作区分支 `thread_access`；不改 `user_id` 时属主是管理员、工作区属主是托管账号，多用户部署关闭同事共享时会分流到 `require_thread_access`（`src/dalton/sharing.py:1439` 起）返回 403；③ 管理员在该共享工作区还没有成员行时，在 `transfer_db` 的**同一事务**里写入成员行（与 `shared_workspaces.add_member`（`src/server/database/shared_workspaces.py:285`）写入相同的列；不直接调用它，因为它自己取连接并提交，过户回滚后成员行会留下），让 `shared_access` 放行（`src/server/services/shared_workspaces/access.py:208` 起）；之后 `thread_reach.hidden` 按 `created_by = actor` 只对管理员显示。含个人集成数据的线程（`has_personal_integration_data` 为真，内容来自该成员的个人日历 / 邮箱）不过户，按私有内容删除（lead 12-09 定：这类内容属于成员个人，且 `enforce_personal_thread_owner_only` 只放行属主）：4d 的①②两类更新都排除这些线程；4a 冻结它们的线程 ID 与附件候选；4f 删除这些线程及其检查点。验收覆盖普通工作区与共享工作区各一条。管理员因此会在共享工作区列表里看到这个工作区。 | 1. `src/dalton/services/member_transfer.py`<br/>2. `src/dalton/database/member_transfer_sql.py`<br/>3. `tests/unit/dalton/test_member_transfer.py`<br/>4. `tests/integration/dalton/test_member_transfer_db.py`（新） | 真实库，调用详情与回放接口实测（同事共享开、关两种配置各跑一遍）：管理员能打开成员自有工作区的线程，以及 D3 私有线程，包括管理员原本不是该共享工作区成员的情况；共享工作区其他成员打不开这些私有线程（404）；已分享线程仍可读；重名工作区 / 任务改名去重；围栏失败整体回滚。 |
| **4e** 过户：备忘录与记忆 | lead 12-09 定：生产 Drive 关着，且上游迁移 163 要求 `team` 空间 `user_id` 为空，原设计「云盘改成 `team` 并改属主」会被拒，所以**云盘过户等打开 Drive 时再做**，本步不改 `drive/service.py`、`drive_mount.py`。`transfer_store` 一个事务（`transfer_member_store`）带代际围栏：① 迁出工作区（`transfer_db` 后属管理员的）的 `<成员>.workspaces.<ws>.*` 记忆改写到 `<管理员>.workspaces.<ws>.*`；② 旧备忘录 `<成员>.memos` 行（目录行 `memo.md` 除外）改到 `<管理员>.memos`，去掉 `moved_to` 标记，Drive 打开后由管理员自己的 `former_memos` 搬进云盘；原件对象键不变，4f 复验时被管理员名下的行引用而保留。管理员已有同名键时改用 `from-<成员>/<键>`（记忆）或 `<键>-from-<成员>`（备忘录）。个人记忆留给 4f 删除（D4(a)）。重跑时已搬的行不在成员名下，什么也不重复。 | 1. `src/dalton/services/member_transfer.py`<br/>2. `src/dalton/database/member_transfer_sql.py`<br/>3. `tests/unit/dalton/test_member_transfer.py`<br/>4. `tests/integration/dalton/test_member_transfer_db.py` | 真实库：记忆与备忘录搬到管理员名下，同名键改名不覆盖；个人记忆、目录行、未过户工作区的记忆留在成员名下；重跑不重复搬；旧代际被围栏拦下。 |
| **4f** 过户：`retire_source_user` | 按 11.3「过户收尾」：先冻结过户版计划，再调用 4a / 4b 的函数处理剩余私有内容（不删线程），最后删 `users` 行。 | 1. `src/dalton/services/member_transfer.py`<br/>2. `src/dalton/services/member_content_purge.py`<br/>3. `tests/unit/dalton/test_member_transfer.py`<br/>4. `tests/integration/dalton/test_member_transfer_db.py` | 收尾前后线程数不变；成员 `store` 前缀为空；过户线程引用的附件、大附件行与对象仍在；在删对象成功之后、删对应记录之前中断，重试仍按已冻结的计划复验并删除剩余记录；过户完成前 `users` 行始终存在。 |
| **4g** 开放选项 | `internal_transfer_enabled=True`；弹窗写明两种选择的后果（D1–D4 的结论）。 | 1. `src/dalton/app/router.py`<br/>2. `web/src/pages/Settings/panels/dalton/MemberRemoveDialog.tsx`<br/>3. `web/src/locales/settings/zh-CN.json`<br/>4. `web/src/locales/settings/en-US.json`<br/>5. `web/src/pages/Settings/panels/dalton/__tests__/DaltonMembersCard.test.tsx`<br/>6. `tests/unit/dalton/test_member_removal_api.py` | 内部成员可选「保留数据」并走完过户闭环；前端单测、`pnpm typecheck`、`make lint` 通过。 |

### 11.6 用户决定（2026-12-09 已定）

用户 12-09 另定：4d 中管理员不是该共享工作区成员时，自动加为普通成员以打开 D3 私有线程（接受副作用：管理员能看到该工作区已分享的对话并在列表里看到它，之后可自行退出）。

用户 12-09 选定：D1 (a) 一并删除；D2 (a) 整个工作区原地保留；D3 (b) 改归管理员，仍为私有；D4 (a) 删除；D5 由 lead 按排期定为 (a)，赶不上时用 (c)（4b 上线前暂停认领到期记录）。下表保留各选项供查阅。

| 编号 | 问题 | 选项 | 推荐 |
|---|---|---|---|
| D1 | 「不保留数据」到期时，成员自有工作区里已对团队或外部分享的内容（组织资料库条目、分享链接与产物、监控面板、共享文档）怎么办 | (a) 一并删除，弹窗写明「需要留的请选择保留数据」；(b) 转给执行删除的管理员；(c) 原地留在匿名账号下 | (a)：与「不保留」的字面意思一致，也沿用 §3.2 第 7 行原定的「自有面板与文档随工作区删除」，无需在回收站模式里再做一套过户 |
| D2 | 「不保留数据」到期时，含合规出版物的工作区怎么办 | (a) 整个工作区原地保留（与现有「有出版物的工作区不能删」规则一致）；(b) 删除线程与文件，只留出版物三张表 | (a)：沿用现有删除守卫，最简单，实际很少出现 |
| D3 | 「保留数据」过户时，成员在共享工作区里的私有线程怎么办 | (a) 删除（§3.2 第 5 行原定）；(b) 改归管理员，仍为私有；(c) 改为对工作区公开 | (b)：管理员已选择保留数据，自有工作区里同样私密的线程也整体过户给管理员，口径一致；实现见 4d：同时改 `conversation_threads.user_id` 与 `created_by` 两列 |
| D4 | 「保留数据」过户时，成员的个人记忆（偏好、个人信息类记忆）怎么办 | (a) 删除；(b) 导出为文件放进过户后的云盘 | (a)：内容描述的是离职成员本人，合并进管理员记忆会误导智能体；工作区记忆照常随工作区过户 |
| D5 | 首批回收站记录 2027-01-07 起到期，如果 4a、4b 届时还没上线 | (a) 保证 4a、4b 在此之前上线；(b) 到期清理先只做身份部分（现状），4b 上线后对已清理的记录补跑内容删除；(c) 4b 上线前暂停认领到期记录 | (a)，赶不上时用 (c)：(c) 只需让 worker 暂不认领到期行，成员在回收站里多留几天没有副作用；(b) 要多做一条补跑路径 |
