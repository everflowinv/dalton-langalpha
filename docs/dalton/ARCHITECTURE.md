# Dalton 系统架构

Dalton 叠在上游 LangAlpha 之上运行，同一套代码通过部署形态（`src/dalton/profile.py`）与能力注册表（`src/dalton/capabilities.py`）同时支持 **Everflow 生产部署** 与 **独立核心安装（Standalone Core）**。代码主体由自有应用包 `src/dalton/*`（运行期业务子包、顶层模块与独立迁移目录 `migrations/`）、独立 Alembic 迁移链（`d001`–`d079`，无 `d034`）、开源及商业研究连接器插件、渠道网关与宿主机 `launchd` 服务组成。

Dalton 用配置覆盖（overlay）和 `DALTON-HOOK` 挂在上游前后端之上，核心研究编排复用 LangAlpha 的沙箱智能体引擎。团队认证与成员档位、部署级加密凭据、预算控制、知识治理、关注列表、财务建模、监控面板、自动化报告、远程 MCP 网关和外部数据源全部收在独立目录和独立 Alembic 迁移链里。

## 1. 与上游 LangAlpha 的关系及双形态边界

Dalton 靠**双形态配置叠加 + 能力注册表 + 目录隔离 + Hook 标记守卫**四层边界，兼顾持续同步上游与双形态清晰解耦：

- **双形态解析（`src/dalton/profile.py`）**：由 `DALTON_PROFILE` / `APP_ENV` 决定当前部署形态（`DeploymentProfile.EVERFLOW` 或 `DeploymentProfile.CORE`，冲突组合在启动时直接报错）。`src/harness/config/file_utils.py:load_yaml_config` 按形态把叠加配置合并在根目录基准配置 `agent_config.yaml`、`config.yaml` 之上：
  - **Everflow 形态**（`APP_ENV=dalton`）：叠加 `agent_config.dalton.yaml`、`config.dalton.yaml`、`src/dalton/dalton.yaml`，编排用 `docker-compose.yml` + `docker-compose.dalton.yml`。
  - **独立核心形态**（`APP_ENV=core` 或 `DALTON_PROFILE=core`）：叠加 `agent_config.core.yaml`、`config.core.yaml`、`src/dalton/dalton.core.yaml`（通过 `apply_core_yaml_overrides` 清空私密默认模型与子代理覆盖，改由已配凭据动态选默认模型），编排用 `docker-compose.yml` + `docker-compose.core.yml`（及 `deploy/standalone/docker-compose.tls*.yml`）。
  - YAML 映射按层级合并，列表则整体替换（例如 `config.dalton.yaml` / `config.core.yaml` 里的 `market_data.providers` 会完整换掉上游默认链）。
- **能力注册表（`src/dalton/capabilities.py`）**：集中登记全部 `CapabilityId` 能力（研究连接器、渠道网关与飞书/Discord/微信、语音转写、对话归档、数据任务、基金自动化、同事共享、个人日历与邮箱、上游研究技能包、远程 MCP 网关等），声明每项能力在 Everflow 与核心形态下的默认值与依赖关系，按 `DALTON_CAP_<NAME>` 环境变量、网页部署设置（`deployment_settings`）与配置文件解析生效状态。路由（`require_capability_dep`）、后台循环（`BACKGROUND_LOOP_REGISTRY`）、工具挂载、技能与工作流条件组装（`src/dalton/content_assembly.py`）和前端显隐（`web/src/hooks/useCapabilities.ts`）统一以此为准。
- **目录所有权（`scripts/dalton/dalton_paths.txt`）**：登记所有 Dalton 独占的文件和目录，包括 `src/dalton/`、`plugins/dalton/`、`plugins/dalton_sec/`、`plugins/dalton_macro/`、`plugins/dalton_company_wiki/`、`plugins/dalton_research_all/`、`plugins/dalton_data/`、`plugins/dalton_discord_history/`、`scripts/dalton/`、`scripts/standalone/`、`config/dalton/`、`deploy/dalton/`、`deploy/standalone/`、`docs/dalton/`、`web/src/pages/Settings/panels/dalton/`、`web/src/components/dalton/` 等。独占路径内无需标 `DALTON-HOOK`。
- **上游文件挂载（`DALTON-HOOK`）**：改到非独占上游文件时，必须在改动行上下 ±25 行内标上 `# DALTON-HOOK(<名字>)`（前端用 JS/TS 注释，Jinja2 用模板注释）即可，核心防御钩子见 `scripts/dalton/check_hooks.sh` 的 `P0_REQUIRED_HOOKS`；同时严禁修改上游受保护模型清单与根目录基础配置。

## 2. 模块地图（`src/dalton/*`）

`src/dalton/` 下的运行期业务子包、顶层模块与迁移目录按职责分为四组：

### 2.1 应用入口、认证权限与部署配置

- `src/dalton/app/`：后端装配入口。`dalton_router`（`src/dalton/app/__init__.py`）聚合知识、发布、覆盖、预算、监控、自动化、关注列表、个人集成、渠道、语音转写、文件下载、公开配置（`GET /api/v1/dalton/public-config`）、分享链接元数据（`public_og.py`）和健康路由，由 `src/server/app/setup.py` 导入挂到 FastAPI 主应用。另有 `internal_llm_router.py`、`internal_usage_router.py`、`internal_model_availability_router.py`、`tracker_calendar_router.py` 等内部路由。
- `src/dalton/profile.py` & `src/dalton/capabilities.py` & `src/dalton/settings.py` & `src/dalton/settings_registry.yaml`：部署形态、能力开关、配置读取（合并 `dalton.yaml` / `dalton.core.yaml`）以及用户可调设置与写入路由登记表。
- `src/dalton/auth/` & `src/dalton/access_tiers.py` & `src/dalton/invites.py` & `src/dalton/sharing.py`：由原单文件拆分为完整认证包（`dispatch.py`、`tokens.py`、`sessions.py`、`passwords.py`、`bootstrap.py`、`roles.py`、`local_router.py`、`cli.py`）。统一支持 `DALTON_AUTH_MODE=supabase`（Everflow 生产）与 `DALTON_AUTH_MODE=local`（独立核心默认，含首位管理员自举、三档单事务邀请与数据库会话撤销复查）；认证顺序固定为服务令牌 → Dalton 认证 → 仅非 Dalton 认证时回落上游所有者判断。成员三档权限（`admin` / `internal` / `external`）与登录名册统一从数据库读取（`dalton_user_roles`、`dalton_members`），管理页支持在线改档，旧环境变量名册已退役。
- `src/dalton/credentials.py` & `src/dalton/deployment_credentials/`：
  - `credentials.py` 实现团队共享模型凭据（读取数据库 `dalton_credential_holder`）及共享 BYOK（自带密钥）出站端点锁定（`enforce_shared_byok_endpoint_policy`，防止成员自定义模型将团队密钥发往非持有人配置的端点）。
  - `deployment_credentials/`（`catalog.py`、`store.py`、`probes.py`、`router.py`、`snapshot.py`、`sandbox_scrub.py`）将部署级凭据与能力开关经 `pgcrypto` + `BYOK_ENCRYPTION_KEY` 对称加密存于 PostgreSQL `deployment_settings` 表，变更记入追加审计表 `dalton_deployment_settings_audit`，服务器 `.env` 同名变量优先并只读锁定；向渠道网关与转写容器提供受令牌保护的运行期凭据拉取接口。

### 2.2 研究资产、知识治理、覆盖与关注列表

- `src/dalton/coverage/`：解析标准覆盖名单 `config/dalton/coverage.yaml`（Core 27 + Watch 78，共 105 家）、维护团队全局唯一覆盖单元（`dalton_coverage_units`、`dalton_sector_members`，迁移 `d041`），提供标的身份解析（`identity.py`）和新建工作区模型查重（`dedup.py`）。
- `src/dalton/watchlist/`：个人三档关注列表（核心 / 跟踪 / 雷达）服务，包括标的增删分档（`service.py`）、各档监控策略与财报日历开关（`policies.py`、`reconciler.py`、`pause_guards.py`）、一致预期估值三列计算（`consensus.py`、`metrics.py`）、自定义列与视图预设（`custom_columns.py`、`views.py`、`table_state.py`）。
- `src/dalton/knowledge/` & `src/dalton/publish/` & `src/dalton/provenance/`：结构化研究知识版本库（`dalton_knowledge_versions`、`dalton_verdicts`）、正式研究发布治理门（`dalton_publish_requests`、`dalton_publications`，Everflow 默认数字核验与语言审查模型为 `gemini-4-hydrogen-medium-oauth`，核心形态经 `src/dalton/llm/role_policy.py` 复用已配主模型并记录审稿模式）与声明来源卡片解析。
- 分享脱敏与工作区文件存储：`src/dalton/share_redaction.py`、`share_media.py`、`share_referenced_files.py` 实现对话分享「内部可见 / 公开可见」两档脱敏与受控文件读取；`src/dalton/storage_refs.py`、`storage_config.py`、`storage_bucket_rules.py`、`workspace_file_stream.py` 实现工作区文件主对象存储镜像与大文件流式下载。

### 2.3 智能体工具、模型预算、外部数据与独立研究宿主

- `src/dalton/tools/` & `src/dalton/middleware/`：注册给智能体的 Dalton LangChain 工具，涵盖知识读写、发布提交、自主任务、同事工作区访问（`colleague_workspace_tools.py` + `src/dalton/colleague_outbound_guard.py` 跨区只读与外发暂停守卫）、研究总监设置与归档确认工具、个人日历与邮箱只读工具、对话内切模型（`thread_model_tools.py`）、周播客读写及自动化报告提交（`automation_report_tools.py`）。自动任务专用工具组标为 `automation_only` 仅在自动任务回合挂载。
- `src/dalton/llm/` & `src/dalton/budget/`：管理模型叠加目录（`native_overlay.json`、`overlay.py`）、团队模型目录版本化管理与价格来源标签、Antigravity 按系列合并与厂商级额度冷却（`antigravity_series.py`）及输出前 503 退避重试、核心版工具调用探测（`tool_probe.py`）、无人值守现金保底（`unattended_cash_fallback.py`）、按实际调用身份记账（`dalton_llm_journal_attempts`）与本地美元预算控制（`LocalBudgetPort`）。
- `src/dalton/research_host/`：独立研究宿主服务（`com.dalton.research-host`，监听 `127.0.0.1:8951`；核心安装以容器运行在 `sandbox-net`），提供开源公司 Wiki 存储与检索（`wiki_store.py`）、跨库联合检索（`federated.py`）、连接器注册表（`connector_registry.py`，支持通过 `DALTON_EXTRA_PLUGINS_DIR` 声明式加载扩展插件如 `dalton-wechat-mp`）、按账号层级的数据源访问控制（`external_access.py` + `src/dalton/research_source_access.py`）及 Everflow 宿主机商业连接器。
- `src/dalton/transcription_service/`：独立语音转写服务（`com.dalton.transcription`，监听 `127.0.0.1:8965`；核心安装为独立容器），前置 `.owner.lock` 排他锁，支持 Seed-ASR 与 Whisper 工作器（容器启动可经令牌拉取网页配置的 Whisper 参数）。
- `src/dalton/embeddings/`：后端直连向量嵌入模块（`client.py`、`config.py`、`metadata.py`），不再经旧研究桥中转；迁移 `d052` 锁定提供商、模型、维度（Everflow 3072 维，核心新装默认 1536 维）与 `task_type`。
- `src/dalton/integrations/`：个人日历与邮箱 OAuth 底座（Google 日历、Gmail、飞书日历、飞书邮箱），包含私密会话门禁、断开清理账本与财报日历官方接口通道（`tracker_calendar.py`）。
- `src/dalton/mcp_gateway/`：可选的远程 MCP 网关（`CapabilityId.MCP_GATEWAY`，默认关闭），提供符合 RFC 8414 / 9728 与 PKCE S256 的自建 OAuth 2.1 授权层（`oauth.py`）、个人访问令牌 `dmcp_`（`pats.py`）、受众隔离与限额守卫（`guards.py`）以及 `/mcp` 端点上的数据与研究工具。
- `src/dalton/extended_hours.py`、`src/dalton/market_data_fallback.py`、`src/dalton/market_data/`、`src/dalton/data_map/`、`src/dalton/web_search/`、`src/dalton/crawl_service/`：美股盘前盘后与周末扩展时段行情补全、`yfinance` 优先 / FMP 兜底、按 `(cache_date, capabilities_fingerprint)` 隔离的数据地图缓存（`d046`）、联网搜索（Everflow 默认 Serper，支持按日期范围搜索；配置了 `GEMINI_API_KEY` 时成员可改选 Gemini Grounding）与 xAI X 检索，以及隔离网络 `crawl` 中的独立网页抓取微服务（`crawler:8100`）。

### 2.4 自主运行、数据任务、监控面板、渠道与可观测性

- `src/dalton/autonomy/` & `src/dalton/automations/`：系统任务聚合视图（`system_jobs.py`，运维任务状态由宿主机定时导出 JSON 文件供后端读取）、定时与股价异动唤醒、前瞻预检与报告恢复投递。
- `src/dalton/data_jobs/`：确定性定时数据任务层，解析 `plugins/dalton_data/data_jobs/manifest.yaml`，脚本资产收拢在 `scripts/dalton/data_assets/`，支持临时 Docker 容器与宿主机双执行器、内存水位检查与完成后自动触发面板发布。
- `src/dalton/monitors/`：团队监控面板平台（[monitors.md](./features/monitors.md)），含四档权限控制、`MONITOR_DATA_JOB_REGISTRY` 数据任务绑定、发布前候选版本递归核验（`d061`）、实时数据内部写入与 HMAC 短时访问授权。
- `src/dalton/notify/` & `src/dalton/channels/`：通知路由（飞书/Discord/个人微信）、卡片格式规整与超大卡片自动拆分、团队运维通知目标（`src/dalton/ops_notify_targets.py`）以及多账号微信、群聊自动开话题、处理中状态反馈、私聊自动附产出文件与系统图表快照、交互动作令牌。
- `src/dalton/services/` & `src/dalton/workflows/` & `src/dalton/conversations/` & `src/dalton/database/` & `src/dalton/observability/`：自动化配置生命周期与乐观锁、渠道与自动化订阅冷却回退、执行历史投递状态聚合、Redis 写入超时与事件循环诊断（`observability/`）、历史团队对话只读归档检索（`conversations/`）与原始 `psycopg3` 异步 SQL 事务层（`database/`）。
- **历史命名沿用（运行时完全解耦）**：`src/dalton/services/openclaw_admin.py`（`GET /api/v1/dalton/openclaw/health` 构建指纹检查）、`src/dalton/database/openclaw_sync.py`、`dalton_openclaw_sync_runs` 表、数据任务环境变量 `OPENCLAW_WORKSPACE` 与宿主机运行数据目录（对应仓库内 var/dalton/openclaw-data）均沿用早期命名，运行时完全由 Dalton 自有进程与受管存储执行（详见 [openclaw-retirement.md](./features/openclaw-retirement.md)）。

## 3. 请求与数据流（独立研究宿主与连接器拆分后）

```
浏览器 / 外部 AI 客户端（可选 /mcp）
   │ Everflow：Tailscale Funnel :8443 → Caddy edge 127.0.0.1:8088（web/releases/current）
   │ 核心安装：deploy/standalone/Caddyfile（loopback / internal / auto / custom HTTPS）
   ▼
FastAPI backend（Everflow 监听 127.0.0.1:8000；核心安装仅监听容器内 :8000，由 edge 统一对外转发）
   ├── 认证与配置：Supabase JWT 或本地账号 / dalton_user_roles / deployment_settings（加密）
   ├── 持久化：PostgreSQL 18 (pgvector) + Redis / Valkey + MinIO（对象存储）
   ├── 向量嵌入：src/dalton/embeddings/ → 直连模型嵌入接口（元数据锁定）
   ├── 远程 MCP（可选）：/mcp（OAuth 2.1 + dmcp_ PAT，CapabilityId.MCP_GATEWAY 默认关）
   ├── 网页抓取：→ crawler 容器 (:8100, crawl 隔离网络, X-Service-Token)
   ├── 语音转写：→ dalton-transcription (:8965 或核心转写容器, DALTON_TRANSCRIPTION_TOKEN)
   ├── 消息投递：→ dalton-channel-gateway (127.0.0.1:8962) → 飞书 / Discord / 多账号微信
   └── 智能体引擎 (PTCAgent / Docker Sandbox)
          ├── 公开 stdio MCP：plugins/dalton_sec/ (SEC EDGAR)、plugins/dalton_macro/ (FRED/财政部)
          ├── 研究宿主 HTTP MCP：→ dalton-research-host (:8951 / 核心 sandbox-net 容器)
          │                      ├── 开源连接器：company-wiki、federated（跨库联搜）
          │                      ├── 商业连接器（Everflow）：alphaengine (:8950)、guidepoint、
          │                      │   sales-notes、tmtb、funda-ai、bbg、estimates、cnhk、
          │                      │   market-regime、community、office
          │                      └── 扩展插件（DALTON_EXTRA_PLUGINS_DIR）：如 dalton-wechat-mp
          └── 缩减后的旧桥 (researchdata_bridge.py, 127.0.0.1:8960, Everflow)
                                 ├── discord-history (plugins/dalton_discord_history/)
                                 ├── /notify、/feishu/*、/internal/market-digest/*、/internal/ai-finance/*
                                 └── /internal/data-tasks/{host-run,host-kill}（及观测期迁移路由转发）
```

数据流关键约束：

1. **容器与宿主机隔离及三类研究凭据分离**：商业数据库、本地索引与供应商密钥全部留在宿主机侧，不注入沙箱。全链路区分三类凭据：① **沙箱只读连接器令牌**（仅访问已启用 `/mcp/<connector>`，不下发厂商密钥或管理令牌）；② **逐请求调用方身份签名**（`X-Dalton-Caller-Token`，携带账号层级用于并发队列与数据源可见性校验）；③ **后端独立管理凭据**（`DALTON_RESEARCH_ADMIN_TOKEN` / `DALTON_BRIDGE_ADMIN_TOKEN` / `DALTON_TRANSCRIPTION_TOKEN` / `INTERNAL_SERVICE_TOKEN`，专用于 `/ingest/*`、`/internal/*` 与转写管理口）。
2. **数据与运维状态去桥化**：对话归档向量嵌入已迁至后端直连（`src/dalton/embeddings/`）；运维任务状态由宿主机 `com.dalton.ops-status-exporter` 定时写 JSON 文件，后端校验后读取展示。
3. **监控面板实时推送**：宿主机 `FeedDaemon`（`scripts/dalton/monitor_feeds/run_feeds.py`）采集行情并计算快照后，经 `PUT /api/v1/dalton/monitors/internal/{slug}/data/{key}`（带 `X-Service-Token`）写入 `dalton_monitor_data`。前端凭 12 小时 HMAC 签名 `grant` 加载静态页面与实时 JSON，每次读取重查成员权限。

## 4. 数据库表与迁移编号

Dalton 在上游库之外维护独立的 Alembic 版本表 `alembic_version_dalton`（配置文件 `src/dalton/alembic.ini`），迁移脚本放在 `src/dalton/migrations/versions/`（编号 `d001`–`d079`，无 `d034`），当前单一头节点为 **`d079`**。自 `d031` 起的实际非线性串联顺序为：

`d031 -> d035 -> d036 -> d032 -> d033 -> d037 -> ... -> d044 -> d045 -> d047 -> d048 -> d046 -> d049 -> d052 -> d050 -> d051 -> d053 -> ... -> d079`

| 迁移范围 | 核心表与数据结构 | 用途说明 |
|---|---|---|
| `d001`, `d007`, `d044`, `d067`, `d079`, `d083` | `dalton_budget_config`（`d079` 起个人日预算留空时跟随团队默认值；`d083` 删除不再读取的时区列，预算日按部署时区计算）、`dalton_budget_task_caps`、`dalton_budget_reservations`、`dalton_llm_journal`、`dalton_llm_journal_attempts`、`dalton_provider_events`、无人值守现金保底账本 | 本地美元预算与预占账本、LLM 逐次调用记账、模型事件（含安全拒答）与无人值守现金保底 |
| `d002`, `d012`, `d051`, `d055` | `dalton_openclaw_sync_runs`、团队模型目录与版本历史表（`d055` 删除未启用价格提醒表） | 原生模型巡检台账、团队模型目录在线增改与退役回滚 |
| `d003`–`d005`, `d021`, `d024` | `dalton_knowledge_versions`、`dalton_verdicts`、`dalton_publish_requests`、`dalton_publications`、`dalton_publication_files`、`dalton_report_issues`、`provenance_records` | 知识版本、跨模型审阅、正式发布、行业知识文档与问题上报 |
| `d006`, `d008`, `d013`, `d037`, `d050`, `d057`, `d062`, `d066`, `d077` | `dalton_watch_state`、`dalton_signals`、`dalton_preflight_log`、`dalton_daily_plans`、`dalton_price_move_firings`、外发配置确认、失败通知回执与后端排空状态表（`d077` 为早期财报任务补写 `metadata.dalton_kind`） | 自主研判状态、唤醒预检、自动化系统执行与外发确认、额度失败回执与部署有界排空 |
| `d009`, `d010`, `d017`, `d022`, `d033`, `d052`, `d065` | `dalton_conversation_cards`、`dalton_wiki_ingests`、`dalton_transcription_jobs`、`dalton_chat_file_uploads`、`dalton_embedding_metadata`、摘要版本表 | 历史对话只读卡片归档、嵌入元数据与维度锁定、Wiki 入库、语音转写与大文件上传登记 |
| `d011`, `d015`, `d023`, `d025`–`d027`, `d041`, `d046`, `d056`, `d074` | `dalton_data_source_health`、`dalton_data_map_cache`、`dalton_data_map_scoped_cache`、`dalton_coverage_units`、`dalton_sector_members`、个人三档关注列表与各档策略表（`d074` 增财报日历开关） | 按能力指纹隔离的数据地图缓存、团队覆盖单元协同与个人三档关注列表策略 |
| `d016`, `d018`, `d020`, `d028`, `d045`, `d047`, `d048`, `d073`, `d075` | `dalton_members`、`dalton_invites`（`d048` 扩至 `admin` 档）、`dalton_user_roles`、`dalton_credential_holder`、本地认证会话与自举表、成员档位导入与审计表、成员删除台账 `dalton_member_removals`（`d075`）、`dalton_plugin_disable_overrides`、`dalton_workspace_sharing`、`dalton_workspace_settings` | 成员三档权限统一落库、团队凭据持有人、本地账号登录与自举、成员删除（数据转交与 30 天回收站）、插件禁用覆写及工作区共享 |
| `d014`, `d019`, `d029`, `d035`, `d040`, `d042`, `d043` | `dalton_notify_deliveries`、`dalton_feishu_read_scopes`、`dalton_data_task_defs`、`dalton_data_task_slot`、`dalton_data_task_runs`、`dalton_internal_feishu_groups`、`dalton_report_delivery_admin_notices`、`automations.reasoning_effort` | 通知投递台账、飞书授权范围、确定性数据任务、公司自动化与任务级思考强度 |
| `d030`–`d032`, `d036`, `d049`, `d053`, `d054`, `d058`, `d069`, `d078` | 渠道身份绑定与会话表、`dalton_channel_weixin_accounts`、`dalton_channel_weixin_account_tokens`、`dalton_channel_weixin_login_sessions`、`dalton_channel_weixin_audit_logs`、群聊机器人话题、动作令牌与上下文菜单草稿表（`d078` 删除渠道交互开关表 `dalton_channel_interrupt_runtime_config`，开关改由部署环境变量决定） | 多渠道接入网关、个人微信多账号、群聊开话题、自动化执行绑定与交互动作令牌 |
| `d038`, `d039`, `d059`, `d060`, `d061` | `dalton_monitors`、`dalton_monitor_members`、`dalton_monitor_data`、`dalton_monitor_publish_runs`、`dalton_monitor_versions`、分享脱敏元数据与分享文档表 | 监控面板元数据、ACL、实时数据、发布前候选核验、公开分享脱敏与分享文档 |
| `d063`, `d064`, `d068`, `d076` | `dalton_deployment_settings_audit`、`dalton_user_integrations`、`dalton_integration_purge_ledger`（`d068` 将飞书应用凭据迁入 `deployment_settings`；`d076` 在 OAuth 授权状态上记录本次是否申请日历写入） | 部署级加密凭据审计、个人日历/邮箱 OAuth 集成与断开清理账本 |
| `d070`, `d071`, `d072` | 远程 MCP 网关 OAuth 2.1 客户端/授权/刷新令牌表、审计日志与 `dalton_mcp_pats` | 远程 MCP 网关授权、个人访问令牌（`dmcp_`）与审计 |

## 5. 宿主机常驻进程（`launchd` 服务概览）

Everflow 的 macOS 宿主机通过 `launchd` 托管常驻与定时服务（模板位于 `scripts/dalton/launchd/`、`scripts/dalton/ops/launchd/`、`scripts/dalton/ops/prod/launchd/` 与 `scripts/dalton/monitor_feeds/`，涵盖生产常驻、数据采集、增量与异地备份及预置守护进程；独立核心安装运行在 Linux Docker Compose 上，不依赖 `launchd`）。带 `StartCalendarInterval` 的定时任务按宿主机本地时区触发（生产完整清单与重启命令见 [OPERATIONS.md §3](./OPERATIONS.md#3-宿主机-launchd-服务运维)）：

- **研究宿主、桥接、转写与消息网关**：`com.dalton.research-host`（`127.0.0.1:8951`，承载宿主机研究连接器与 Guidepoint/AlphaEngine 排他锁）、`com.dalton.researchdata-bridge`（`127.0.0.1:8960`，保留 `discord-history`、飞书/通知、市场摘要/AI Finance 与宿主数据任务入口）、`com.dalton.transcription`（`127.0.0.1:8965`，独立语音转写服务）、`com.dalton.channel-gateway`（`127.0.0.1:8962`，飞书 / Discord / 多账号微信网关）、`com.dalton.host-task-daemon`（`127.0.0.1:8952`，执行宿主机数据任务的独立守护进程，部署时随研究宿主一起自检并重启）。
- **研究数据代理、公众号同步与计量**：`com.dalton.alphaengine-mcp`（`127.0.0.1:8950`）、`com.dalton.alphaengine-desktop-watchdog`（120s 巡检）、`com.dalton.guidepoint-mcp-proxy`（`127.0.0.1:8943`，研究宿主接管后 Guidepoint 归属在 `:8951`）、`com.dalton.wechat-mp-sync` & `com.dalton.wechat-mp-backfill`（公众号文章库每日同步与补库）、`com.dalton.usage-collector`（60s 用量账本采集）。
- **实时看板采集与状态导出**：`com.dalton.monitor-feeds`（交易时段 60s 轮询，推送 `cn-intraday` 与 `hk-momentum` 实时快照）、`com.dalton.ops-status-exporter`（定时导出运维任务状态 JSON 文件供后端读取）。
- **生产底座与灾备**：`com.dalton.colima`（容器虚拟机）、`com.dalton.backend-watchdog`（60s 巡检）、`com.dalton.portwatch`（300s 端口观测）、`com.dalton.pg-basebackup`（PostgreSQL 18 每日增量 / 每周全量物理备份）、`com.dalton.pg-backup`（本地逻辑备份）、`com.dalton.config-git-backup`、`com.dalton.db-offsite`、`com.dalton.data-backup`（三层异地加密备份）。

## 6. 外部依赖

- **数据库与缓存**：PostgreSQL 18 + `pgvector`（`scripts/dalton/Dockerfile.postgres`）、Redis（Everflow）或 Valkey 8（独立核心版，服务名仍为 `redis`）、MinIO（对象存储，供语音转写、聊天大文件与工作区文件主存储使用）。
- **认证与反向代理**：Everflow 使用 Supabase Auth（`DALTON_AUTH_MODE=supabase`）+ Caddy `edge`（挂载 `./web/releases:/srv-releases:ro`）+ Tailscale Funnel（`:8443 → 127.0.0.1:8088`）；独立核心版使用内置本地认证（`DALTON_AUTH_MODE=local`）+ `deploy/standalone/Caddyfile`（支持 `loopback` / `internal` / `auto` / `custom` 四种 TLS 模式）。
- **金融数据源与 AI 模型**：
  - 通用 / 核心：SEC EDGAR（`plugins/dalton_sec/`）、FRED 与美国财政部（`plugins/dalton_macro/`）、Yahoo Finance、FMP、公司 Wiki（`plugins/dalton_company_wiki/`）以及任意支持工具调用的 BYOK 模型 API 或自定义网关；
  - Everflow 扩展：`langalpha-data`、Tushare、akshare、腾讯/新浪/东方财富/港交所/深交所公开接口、AlphaEngine、Guidepoint、Bloomberg 只读导出（BBG）、公众号文章库（`dalton-wechat-mp`）、Google Gemini Grounding、xAI X 检索，以及团队 OAuth / API Key 接入的 Anthropic、OpenAI、Google Antigravity、xAI、Meta Muse、DeepSeek、Zhipu、MiniMax 等。
- **团队协同与渠道**：飞书开放平台（卡片、群聊、文档授权、个人日历与邮箱）、Google Workspace（个人日历与 Gmail、财报日历官方接口）、Discord、个人微信 iLink，以及用于异地灾备的 GitHub 私有仓库与 Google Drive（`rclone`）。
