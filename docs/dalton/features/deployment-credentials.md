# 设计：部署级凭据与配置网页化（含全量环境变量清单审计）

> **设计定位**：面向独立核心版（Standalone Core，客户自托管交付形态）与 Everflow（内部生产形态）统一实施的部署级集成凭据管理方案  
> **关联特性**：个人连接器设计（`docs/dalton/features/google-workspace-official.md`，负责成员授权流程、回调路由、`state`〔一次性防跨站状态参数〕核销、会话校验、回调日志脱敏、个人令牌及能力开关与交付批次）、独立核心版能力门控体系（`src.dalton.capabilities`）、上游部署设置服务（`src/server/services/setup_settings`）  
> **状态**：**第 4 批最终定稿 + 12-02 声明式归属调整（第 1–3 批已上线 · 第 4 批按归属机制直接开发）** — **第 1 批（B1 现共 10 项，迁移 `d063` 首批上线 6 项凭据后补齐 4 项个人连接器能力开关）、第 2 批（B2–B4 共 49 项）与第 3 批（B5 共 19 项 + 飞书主管理员 Vault 迁移 `d068`，当前迁移链头为 `d069`）已全部上线；12-02 增补声明式归属调整（见 §2.1）：部署级凭据按「a 平台底座 / b 跟能力开关 / c 跟插件与搜索清单 / d 跟模型厂商」四类归属动态汇总与过滤，仅在对应能力、插件或模型厂商启用时展示与校验，独立核心版与 Everflow 共用同一套过滤逻辑（形态差异由 `src.dalton.capabilities` 默认值、启用插件与模型目录自然决定）；完整复用第 1–3 批 `deployment_settings` 加密存储、`env > saved > unset` 来源优先级、`d063` 仅追加审计与 Redis 广播底座，零新增数据库迁移（维持链头 `d069`）；B6 中 LLM 密钥由编译后模型目录自动推导，向量与转写参数随对应能力开关动态显隐，默认与无人值守现金兜底按已配凭据动态选取首个可用按量 API 模型，转写容器启动拉取一次并配合 `transcription_hint` 重启提示，新增免登录 `GET /api/v1/dalton/public-config` 下发登录前公开参数；实施顺序先落地 b、d 类改造在途步骤 `4c'`，再推进 `4a → 4b → 4d → 4e → 4f`，最后在 `4g` 收口 c 类插件与搜索清单声明**；本文唯一定义部署级凭据的环境变量键名清单、加密存储、来源优先级、对外读取接口契约、沙箱凭据隔离与注入边界、网页展示、管理员鉴权与审计；成员 OAuth（开放授权协议）授权全链路与能力开关定义统一归口个人连接设计。

---

## 一页摘要（结论先行）

1. **核心结论**：将全仓基线 **462 个**配置类环境变量划分为四类治理边界——**A 类（225 项）**基础设施、密码学根密钥、独立进程启动及内部服务连接参数与可选外部对象存储底座保留在环境配置文件（`.env`）及容器编排层，核心必需项由安装脚本 `scripts/standalone/init.sh` 自动生成；**B 类（116 项，含第 1 批 B1 共 10 项已上线；第 2 批 B2–B4 共 49 项开放 26 项、合并别名 2 项、留归环境或个人密钥库 21 项已上线；第 3 批 B5 共 18 项开放 16 项、留归 `.env` 2 项已上线；第 4 批 B6 共 38 项定稿开放 36 项、合并兼容别名 2 项）**第三方集成凭据、通用业务配置与可选能力开关收敛至管理员网页填写；**C 类（94 项）**Everflow 宿主机私有桥接、Supabase（托管身份认证后端服务）配置与托管平台专属配置留在生产环境 `.env` 及宿主机配置文件；**D 类（27 项）**前端 Vite（前端构建工具）构建期变量中 **12 项**保留构建期确定、**12 项**经运行期公开接口或能力接口下发（其中 `VITE_SUPPORT_CONTACT_ENABLED` 在 `oss` 宿主模式下属上游多租户平台空操作）、**3 项**按历史遗留清理与上游平台边界归档。同时在 **§1.7** 完成脚本覆写变量（`scripts/standalone/*.sh`、`scripts/standalone/*.py` 29 项归 A6、`scripts/dalton/ops/**/*.sh`、`export_ops_status.py` 与 `docker_build_backend.sh` 179 项归 C3）与 `src/`、网关及插件增量变量（63 项）共 **271 项**的全量归档对账（全仓累计归档 **733 项**：A 类 290 + B 类 116 + C 类 300 + D 类 27）。
2. **存储、唯一读取契约、独立进程启动拉取与热同步底座**：直接沿用上游迁移 `148_deployment_settings.py` 的 PostgreSQL（关系型数据库）逐键加密配置表 `deployment_settings`（每行一个 `name` 主键与 `BYTEA`〔二进制字节数组〕密文，经 `pgcrypto`〔PostgreSQL 内置密码学扩展〕对称加密并绑定 `BYOK_ENCRYPTION_KEY`）。Dalton 迁移 `d063_deployment_settings_audit.py` 已建立单行修订元数据表 `dalton_deployment_settings_meta`、挂载语句级防删改清空触发器的仅追加写入（Append-Only）审计表 `dalton_deployment_settings_audit` 及存量沙箱飞书密钥清理状态表 `dalton_sandbox_feishu_vault_scrub`；写入按凭据组（`credential_group`）整组校验，与乐观锁版本核对、审计追加在同一数据库连接同一事务内串行提交，提交成功后发出 Redis（内存键值与发布订阅中间件）`setup_settings:changed` 通知并返回已提交 `revision` 与待应用标记。读取在单个 `REPEATABLE READ`（可重复读事务隔离级别）快照内同时读取修订号 `revision` 与全表密文行（逐行配合 `SAVEPOINT`〔事务保存点〕隔离坏密文容错），并在各工作进程内原子切换不可变凭据快照引用；本文 §2.3 唯一定义对外读取接口 `get_credential_group(group_name)` 与异步 `resolve_credential_group(group_name)`（返回 `CredentialGroupResult`，统一按 **`env > saved > unset`** 选定唯一来源，覆盖第 1–3 批已上线凭据组及第 4 批 LLM / Embedding / Whisper 凭据组）。渠道网关（第 3 批 `POST .../channels/internal/runtime-credentials`）与核心版语音转写服务（第 4 批 `POST .../transcriptions/internal/runtime-credentials`）均采用独立进程启动时拉取一次、网页保存后提示重启对应服务的轻量模式。布尔开关统一采用三态存储（网页开启写 `"true"`、网页关闭写显式 `"false"`、点击「恢复默认」执行 `DELETE`〔数据库删行语句〕删行）。在上游 `src/server/services/setup_settings/` 与模型路由放置薄钩子 `DALTON-HOOK(deployment-credentials)`，表单元数据与写入白名单全部自持于 `src/dalton/deployment_credentials/`。
3. **管理员界面展示、来源徽标与跨设计引用边界**：核心安装与 Everflow 共用同一管理面板 **「设置 → 团队管理 → 集成凭据」**（路由参数 `?tab=deploymentCredentials`，采用 `React.lazy`〔React 组件异步懒加载机制〕按需加载）。已由真实进程环境或 `.env` 提供的变量通过启动快照识别为整组只读锁定；页面展示的 Google 与飞书 Redirect URI（授权回调地址）由后端读取个人连接设计（`docs/dalton/features/google-workspace-official.md`）导出的回调路由代码常量与 `PUBLIC_APP_URL` 动态拼接生成；个人连接器的能力开关名称、各形态默认值、成员「设置 → 外部集成」入口与交付批次统一引用个人连接设计。Google 个人授权要求回调地址具备公网可达的公共顶级域名后缀（Public Suffix）`https://` 地址或采用 Google 允许的本机回环地址（`http://localhost` / `http://127.0.0.1`），前置条件未满足时页面展示原因说明并置灰 Google 开关。第 3 批完成 `d068` 迁移后已开放飞书应用双键网页维护；第 4 批开放 B6 兜底模型、向量嵌入与核心版 Whisper 转写配置卡片，保存 Whisper 配置后展示 `transcription_hint` 重启提示。
4. **可验证登录会话鉴权、全响应脱敏、沙箱三层隔离与真实凭据探测**：保持上游免用户登录向导 `/api/v1/setup/*` 关闭，专用网页会话管理员依赖守卫 `/api/v1/dalton/deployment-settings` 仅在「可验证的网页登录会话（`local` 或 `supabase`）+ 管理员角色」下开放读写与探测；对服务令牌（`X-Service-Token`）及核心版免密回退身份（`DALTON_AUTH_MODE=oss`）统一返回 `403 Forbidden`（禁止访问），免密模式下前端放行展示纯静态「请先启用管理员登录模式」提示页（与架构决策 AD5 一致）。所有接口响应（含正常返回、请求体校验错误、`/test` 探测响应）与服务端日志统一执行密钥脱敏；服务端专属密钥（含第 4 批全部 22 项 LLM 密钥、`DALTON_EMBEDDING_API_KEY`、`DALTON_WHISPER_API_KEY`）通过目标键名与源变量名双检拒载、高熵值擦除及 Vault 同步剔除与工作区沙箱隔离。成员 OAuth 回调核销、原会话检查、回调查询串脱敏与个人令牌管理统一参见 `docs/dalton/features/google-workspace-official.md`。
5. **分批定稿与声明式收口闭环**：**第 1 批（迁移 `d063`）、第 2 批与第 3 批（迁移 `d068`，当前链头 `d069`）已全部上线**；**第 4 批结合 12-02 声明式归属调整交付开发**——① 字段增加 `owner`（归属能力 ID / 插件或搜索服务商名 / 模型厂商 ID），仅在对应功能启用时显示与要求，库内已保存密文与 `get_credential_group()` 读取接口原样保留，核心安装与 Everflow 运行同一套过滤逻辑；② d 类模型厂商密钥由编译后模型目录自动推导，b 类向量与转写参数跟能力开关走，c 类行情、SEC 与网页搜索密钥由插件 `deployment_blueprints`（复用 `VaultBlueprint` 结构）和搜索清单汇总；③ 默认模型与无人值守现金兜底动态选取首个可用按量 API 模型，核心版转写容器启动拉取一次并收紧密钥去向隔离，新增免登录 `GET /api/v1/dalton/public-config`；按 **「步骤 4c'（b+d 归属底座改造）→ 4a → 4b → 4d → 4e → 4f → 4g（c 类插件清单迁移）」** 分步上线，每步约 1 小时、涉及 10 个文件以内。

---

## 1. 全量环境变量清单审计

**本节结论**：全仓基线审计 `.env.core.example`（89 项）、`.env.example`（112 项）、`web/.env.dalton`（2 项）、`src/`（含 `src/config`、`src/server`、`src/ptc_agent`、`src/tools`、`src/llms`、`src/observability`、`src/utils`、`src/dalton`）、`plugins/`、`scripts/`、渠道网关 `integrations/dalton-channel-gateway`、`docs-site/` 及前端 `web/` 实际读取的 **462 个**核心配置环境变量（见 §1.2–§1.5，四个主分类严格互斥）；内部状态标记、子进程上下文注入与测试专用覆盖项单列于 §1.6；§1.7 将全仓脚本调优覆写变量（208 项）与 `src/`、网关及插件增量变量（63 项）共 **271 项**完整归档，全仓累计对账 **733 项**。

### 1.1 分类统计总表

| 分类 | 定位与治理方式 | 基线子分组构成（§1.2–§1.5） | 基线数量 | 增量归档（§1.7） | 合并总数 | 核心安装是否需要 |
|---|---|---|---:|---:|---:|---|
| **A 类：基础设施、进程启动配置与可选外部存储底座** | 保留在 `.env` 与容器编排层；核心必需项由 `scripts/standalone/init.sh` 自动生成，网关/转写连接与启动参数及可选外部云存储底座按需配置 | A1 网络域名与证书（18）+ A2 认证与密码学根密钥（15）+ A3 PostgreSQL 数据库（16）+ A4 Redis 缓存（8）+ A5 对象存储底座（67）+ A6 沙箱、中继、网关连接与容器编排（101） | **225** | **+65**（独立核心脚本覆写 29 + D6 基础设施/存储/诊断与网关调优 20 + 研究桥第 4 批 1 + 个人邮箱第 2 批 2 + MCP 网关 6 + 语音转写工作器 3 + 数据库与对象存储兼容回退 4） | **290** | 核心必需子集由 `init.sh` 自动生成；外部云存储/SSH 网关/渠道网关/转写底座按需配置 |
| **B 类：第三方集成凭据与业务开关** | 收敛至管理员网页「设置 → 团队管理 → 集成凭据」逐键加密存储，成组原子读取，布尔开关显式存 `true`/`false`，支持 `.env` 显式赋值时优先锁定只读（B2–B4 中 21 项与 B5 中 2 项固定协议地址留归 `.env` / 个人密钥库，见 §5.2.2 与 §5 第 3 批） | B1 Google OAuth、飞书应用与事件验签凭据及个人连接器能力开关（10）+ B2 公开金融与 SEC（7）+ B3 搜索与抓取（8，含 `FIRECRAWL_API_KEY_2…N` 动态密钥池）+ B4 通用显示、监控与外部扩展（35）+ B5 多渠道机器人凭据与运行期开关（18）+ B6 兜底 LLM / Embedding / 转写（38） | **116** | **+0**（动态密钥池复用 `FIRECRAWL_API_KEY` 主项归档） | **116** | 网页开放项全部按需选填；标准登录模式新装直接通过网页管理 |
| **C 类：Everflow 生产与托管平台专属** | 留在 Everflow 生产 `.env` / `~/.config/dalton/*.env` 或上游云平台配置，核心安装默认关闭并隐去 | C1 宿主机研究桥与专有能力开关（37）+ C2 Supabase 团队认证与私有连接器（26）+ C3 Mac 宿主机守护与灾备（16）+ C4 上游 Ginlix 托管平台专属（15） | **94** | **+206**（D6 内部数据任务/日历自动化 6 + Everflow 运维发布备份脚本与状态导出覆写 179 + 研究桥第 4 批 14 + 个人邮箱第 2 批 1 + 渠道网关 Discord 历史接口 3 + 宿主数据任务守护进程 2 + 飞书文档默认群授权 1） | **300** | 否（核心安装默认关闭并隐去） |
| **D 类：前端构建期变量（`VITE_*` 及构建插件变量）** | 区分构建期静态打包与符号表上传项、以及可收敛至后端运行期读取项 | D1 保留在构建期确定（12）+ D2 改为运行期从后端读取（12）+ D3 历史遗留与上游平台专属（3） | **27** | **+0** | **27** | 核心前端构建由 `Dockerfile.edge` 自动注入默认值 |
| **合计** | **全仓已归档配置环境变量（四类互斥；§1.2–§1.5 基线 462 项 + §1.7 增量账本 271 项）** | **19 个业务子表 + §1.7 增量归档表** | **462** | **+271** | **733** | — |

---

### 1.2 A 类：基础设施、进程启动配置与可选外部存储底座（保留在 `.env`，共 225 项）

> **治理准则**：A 类变量包含三部分：① 数据库连接、加密根密钥（用于解密数据库中的 B 类凭据）、容器网络与反向代理端口，必须在后端连接数据库前就绪，由 `scripts/standalone/init.sh` 自动生成；② 渠道网关与语音转写等独立服务连接后端或后端附带内部服务令牌回拨网关所需的拓扑与启动参数（监听地址、内部服务连接地址、环境文件路径）；③ 可选外部对象存储底座（核心版默认使用内置 MinIO；替换外部 S3 兼容存储或 Cloudflare R2 时配置 `STORAGE_*`〔回退 `AWS_*` / `S3_*`〕，替换阿里云对象存储时配置 `OSS_*`，均在存储客户端启动初始化时读取一次）。  
> **运维生效约定**：修改 `.env` 中的容器环境变量后须执行 `docker compose up -d <service>` **重建容器**以注入新环境（单纯 `docker compose restart` 会沿用旧容器创建时的环境快照）；修改镜像构建参数须执行 `docker compose build <service> && docker compose up -d <service>` **重新构建镜像并重建容器**；宿主机原生守护进程修改配置后执行 `launchctl kickstart -k` **重启守护进程**。

#### A1. 部署形态、监听网络、域名与 TLS（传输层安全协议）证书（18 项）

| 变量名 | 来源 | 用途 | 谁读取 | 读取时机 | 改动后生效方式 | 核心安装是否需要 |
|---|---|---|---|---|---|---|
| `APP_ENV` | `.env.core.example`, `.env.example`, `src/dalton/profile.py` | 指定运行环境档位（`core` / `dalton` / `production`） | `src/dalton/profile.py`, `src/dalton/settings.py`, `docs-site` | 每次使用（`profile.py` 动态解析，配置缓存按需重建） | 重建 `backend` 容器并重新构建 `edge` 镜像与容器 | 是（`init.sh` 写入 `core`） |
| `DALTON_PROFILE` | `.env.core.example`, `src/dalton/profile.py` | 显式指定安装形态（`core` 或 `everflow`） | `src/dalton/profile.py`, `deploy/standalone/Dockerfile.edge` | 每次使用 / 边缘镜像构建期 | 重建 `backend` 容器并重新构建 `edge` 镜像与容器 | 是（`init.sh` 写入 `core`） |
| `DALTON_ENABLED` | `src/dalton/settings.py` | 控制是否启用 Dalton 扩展能力总开关 | `src/dalton/settings.py:is_dalton_enabled` | 每次使用 | 重建 `backend` 容器（涉及路由挂载） | 选填（默认开启） |
| `HOST_MODE` | `.env.core.example`, `.env.example`, `src/config/env.py` | 指定宿主运行模式（`oss`〔开源自托管模式〕或 `platform`〔多租户云平台模式〕） | `src/config/env.py`（模块常量） | 启动一次 | 重建 `backend` 容器 | 是（固定 `oss`） |
| `DALTON_HOST_PLATFORM` | `.env.core.example`, `src/dalton/settings.py` | 标识宿主机操作系统类型（`linux` 或 `macos`）以控制默认桥接行为 | `src/dalton/settings.py`, `scripts/dalton/ops/` | 每次使用 | 重建 `backend` 容器 | 是（`init.sh` 按宿主机写入） |
| `DOMAIN` | `.env.core.example`, `scripts/standalone/init.sh` | 部署实例主域名，用于合成访问地址与自动申请证书 | `scripts/standalone/init.sh`, `deploy/standalone/Caddyfile` | 安装生成期 / Caddy（边缘反向代理与自动证书服务器）启动一次 | 重跑 `init.sh --domain` 同步 `PUBLIC_APP_URL` 并重建 `edge` 与 `backend` 容器 | 是（`init.sh --domain` 写入） |
| `PUBLIC_APP_URL` | `.env.core.example`, `.env.example`, `src/config/env.py` | 浏览器访问前端应用的公开根地址（用于构造分享链接与 OAuth 回调地址） | `src/config/env.py`, `docker-compose.core.yml`, `docs-site` | 启动一次 | 重建 `backend` 与 `edge` 容器 | 是（`init.sh` 自动合成） |
| `SERVER_BASE_URL` | `.env.core.example`, `.env.example`, `src/config/env.py` | 服务端对外基准地址（用于拼接回调与内部元数据链接） | `src/config/env.py`, `src/dalton/settings.py` | 启动一次 | 重建 `backend` 容器 | 是（`init.sh` 自动合成） |
| `LANGALPHA_LISTEN_URL` | `server.py`, `src/config/env.py` | 由主进程 `server.py` 注入给工作进程的本机监听地址（作为 `SERVER_LOOPBACK_URL` 缺省回退） | `src/config/env.py` | 启动一次 | 重启后端主进程 | 否（由启动器自动设置） |
| `LANGALPHA_STARTUP_REFUSALS` | `server.py`, `src/server/app/setup.py` | 多工作进程启动自检拒启信号文件路径（子进程启动失败时通知主进程停止反复拉起） | `src/server/app/setup.py` | 启动一次 | 重启后端主进程 | 否（由启动器自动设置） |
| `HOST_IP` | `src/config/env.py` | 本机开发模式下宿主机局域网地址覆盖 | `src/config/env.py` | 启动一次 | 重启本机开发后端进程 | 否 |
| `DALTON_TLS_MODE` | `.env.core.example`, `docker-compose.core.yml` | 边缘网关证书模式（`loopback` / `auto`〔ACME 自动证书管理环境〕/ `internal` / `custom`） | `scripts/standalone/init.sh`, `deploy/standalone/Caddyfile` | `edge` 容器启动一次 | 重建 `edge` 容器 | 是（`init.sh` 按参数生成） |
| `DALTON_EDGE_PORT` | `.env.core.example`, `docker-compose.core.yml` | HTTP 明文回环模式或外层反代回源监听端口 | `docker-compose.core.yml`, `docker-compose.dalton.yml` | 容器编排启动一次 | 执行 `docker compose up -d edge` 重建容器端口映射 | 是（默认 `8088`） |
| `DALTON_EDGE_TLS_BIND` | `.env.core.example`, `src/dalton/settings.py` | TLS 模式下边缘网关宿主机绑定地址（如 `0.0.0.0` 或 `127.0.0.1`） | `docker-compose.core.yml`, `src/dalton/settings.py` | 容器编排启动一次 | 执行 `docker compose up -d edge` 重建容器 | 是（`init.sh` 自动生成） |
| `DALTON_EDGE_HTTP_PORT` | `.env.core.example`, `docker-compose.core.yml` | TLS 模式下 80 端口挑战与重定向映射端口 | `docker-compose.core.yml`, `scripts/standalone/init.sh` | 容器编排启动一次 | 执行 `docker compose up -d edge` 重建容器 | 是（默认 `80`） |
| `DALTON_EDGE_HTTPS_PORT` | `.env.core.example`, `docker-compose.core.yml` | HTTPS（安全超文本传输协议）对外服务监听端口 | `docker-compose.core.yml`, `scripts/standalone/init.sh` | 容器编排启动一次 | 执行 `docker compose up -d edge` 重建容器 | 是（默认 `443`） |
| `DALTON_TLS_CERT_DIR` | `.env.core.example`, `docker-compose.core.yml` | 自定义证书模式（`DALTON_TLS_MODE=custom`）宿主机证书挂载目录 | `docker-compose.core.yml` | 容器编排启动一次 | 执行 `docker compose up -d edge` 重建容器 | 选填（仅自定义证书需要） |
| `DALTON_CADDY_HOST` | `docker-compose.core.yml`, `deploy/standalone/Caddyfile` | 传递给 Caddy 的站点匹配主机头表达式 | `docker-compose.core.yml`, `deploy/standalone/Caddyfile` | `edge` 容器启动一次 | 重建 `edge` 容器 | 选填（由编排默认推导） |

#### A2. 认证模式、密码学主密钥与内部服务令牌（15 项）

| 变量名 | 来源 | 用途 | 谁读取 | 读取时机 | 改动后生效方式 | 核心安装是否需要 |
|---|---|---|---|---|---|---|
| `DALTON_AUTH_MODE` | `.env.core.example`, `.env.example`, `src/dalton/settings.py` | 选择身份认证后端（`local` 本地账号 / `supabase` / `oss` 开发回环） | `src/dalton/settings.py`, `src/server/utils/api.py` | 启动校验一次 + 每次请求分派 | 重建 `backend` 容器（第 4 批前同步重新构建 `edge` 镜像与容器） | 是（公网域名 `init.sh` 写入 `local`，回环试用写入 `oss`） |
| `DALTON_ALLOW_DEV_OSS_AUTH` | `.env.core.example`, `src/dalton/settings.py` | 显式允许本机回环开发免密 `oss` 模式通过启动安全门禁 | `src/dalton/settings.py`, `scripts/standalone/init.sh` | 启动一次 | 重建 `backend` 容器 | 是（生产为 `false`，回环试用写入 `1`） |
| `AUTH_USER_ID` | `.env.core.example`, `.env.example`, `src/config/env.py` | 免密 `oss` 开发模式下映射的默认单用户标识 | `src/config/env.py`, `plugins/dalton/` | 启动一次 | 重建 `backend` 容器 | 选填（仅试用模式使用） |
| `DALTON_AUTH_COOKIE_SECURE` | `.env.example`, `src/dalton/settings.py` | 控制本地登录刷新会话 Cookie（浏览器小型状态凭证）是否附加 `Secure` 属性 | `src/dalton/settings.py`, `src/dalton/auth/` | 每次签发会话时读取 | 重建 `backend` 容器后对新登录生效 | 选填（按协议自动推导） |
| `DALTON_WS_ALLOW_QUERY_TOKEN` | `.env.example`, `src/dalton/settings.py` | 控制 WebSocket（全双工长连接协议）握手是否接受查询参数令牌兜底 | `src/dalton/settings.py`, `src/server/auth/ws_auth.py` | 每次握手读取 | 重建 `backend` 容器 | 否（默认关闭） |
| `BYOK_ENCRYPTION_KEY` | `.env.core.example`, `.env.example`, `src/server/database/encryption.py` | 数据库静态加密主密钥（同时加密 `deployment_settings`、`user_api_keys`、`user_vault_secrets` 等全部密文列） | `src/server/database/encryption.py` | 每次读写密文列时传入 `pgp_sym_encrypt` | **保持固定**；轮换时须执行专用重加密迁移脚本并重建 `backend` 容器 | 是（`init.sh` 生成高熵随机值） |
| `JWT_SIGNING_SECRET` | `.env.core.example`, `.env.example`, `src/dalton/settings.py` | `DALTON_AUTH_MODE=local` 下签发与核验短期访问 JWT（JSON 网络签名令牌）的对称密钥 | `src/dalton/auth/tokens.py`, `src/dalton/settings.py` | 启动校验长度 + 每次签发/验签 | 重建 `backend` 容器（旧登录态同步失效需重登） | 是（`init.sh` 生成 64 字符十六进制） |
| `BOOTSTRAP_SETUP_TOKEN` | `.env.core.example`, `.env.example`, `src/dalton/auth/` | `DALTON_AUTH_MODE=local` 新装空库首次访问 `/setup/admin` 创建初始管理员时核验的一次性引导口令 | `src/dalton/auth/`, `scripts/standalone/init.sh` | 首次管理员自举时读取（自举完成后永久锁死） | 自举前重建 `backend` 容器生效；自举完成后锁定归档 | 是（`init.sh` 自动生成） |
| `INTERNAL_SERVICE_TOKEN` | `.env.core.example`, `.env.example`, `src/config/settings.py` | 后端与渠道网关、内部管理端点通信的共享鉴权令牌（`X-Service-Token` 请求头） | `src/config/settings.py`, `src/dalton/settings.py`, `channel-gateway` | 每次内部调用核验（网关侧启动加载一次） | 重建 `backend` 与 `channel-gateway` 容器（或重启宿主机网关进程） | 是（`init.sh` 自动生成） |
| `EGRESS_RELAY_SECRET` | `.env.core.example`, `.env.example`, `src/config/env.py` | 沙箱与后端出站代理中继服务之间的签名认证密钥 | `src/config/env.py`, `docker-compose.core.yml` | 启动一次 | 重建 `backend`、`egress-relay` 及工作区沙箱容器 | 是（`init.sh` 自动生成） |
| `DALTON_CHAT_UPLOAD_SIGNING_SECRET` | `.env.core.example`, `src/dalton/services/chat_uploads.py` | 聊天大文件分片上传令牌的签名密钥 | `src/dalton/services/chat_uploads.py` | 每次签发/核验上传票据时读取 | 重建 `backend` 容器（在途上传重传） | 是（`init.sh` 自动生成） |
| `DALTON_TRANSCRIPTION_TOKEN` | `.env.core.example`, `src/dalton/settings.py` | 后端与独立语音转写容器双向调用（提交转写与启动拉取凭据）的专用内部鉴权令牌 | `src/dalton/settings.py`, `src/dalton/transcription_service/` | 每次内部转写与凭据同步请求读取 | 重建 `backend` 与 `transcription` 容器 | 选填（部署 `--profile transcription` 转写底座前由运维在 `.env` 配置高熵随机值） |
| `DALTON_TRANSCRIPTION_TICKET_SECRET` | `.env.core.example`, `src/dalton/settings.py` | 语音转写浏览器直传音频对象存储票据的签名密钥 | `src/dalton/settings.py`, `src/dalton/services/transcriptions.py` | 每次签发票据读取 | 重建 `backend` 容器 | 选填（部署转写底座前由运维在 `.env` 配置高熵随机值） |
| `DALTON_LOCAL_SESSION_TTL_DAYS` | `src/dalton/auth/tokens.py` | 本地账号刷新会话有效期天数 | `src/dalton/auth/tokens.py` | 每次创建会话读取 | 重建 `backend` 容器后对新会话生效 | 选填（内置默认值） |
| `DALTON_REFRESH_GRACE_SECONDS` | `src/dalton/auth/sessions.py` | 本地账号刷新令牌并发轮换宽限期秒数 | `src/dalton/auth/sessions.py` | 每次刷新令牌读取 | 重建 `backend` 容器 | 选填（内置默认值） |

#### A3. PostgreSQL 数据库、记忆库与连接池（16 项）

| 变量名 | 来源 | 用途 | 谁读取 | 读取时机 | 改动后生效方式 | 核心安装是否需要 |
|---|---|---|---|---|---|---|
| `DB_TYPE` | `.env.core.example`, `.env.example` | 主数据库类型标识（固定 `postgresql`） | `src/config/settings.py`, `src/server/database/pool.py` | 启动一次 | 重建 `backend` 容器 | 是（固定 `postgresql`） |
| `DB_HOST` | `.env.core.example`, `.env.example` | PostgreSQL 主机名或容器服务名 | `src/config/settings.py`, `scripts/standalone/` | 启动一次 | 重建 `backend` 容器 | 是（默认 `postgres`） |
| `DB_PORT` | `.env.core.example`, `.env.example` | PostgreSQL 监听端口 | `src/config/settings.py`, `scripts/standalone/` | 启动一次 | 重建 `backend` 容器 | 是（默认 `5432`） |
| `DB_USER` | `.env.core.example`, `.env.example` | PostgreSQL 连接用户名 | `src/config/settings.py`, `docker-compose.core.yml` | 启动一次 | 重建 `postgres` 与 `backend` 容器 | 是（默认 `postgres`） |
| `DB_PASSWORD` | `.env.core.example`, `.env.example` | PostgreSQL 数据库密码 | `src/config/settings.py`, `docker-compose.core.yml` | 启动一次 | 同步修改数据库角色密码并重建 `backend` 容器 | 是（`init.sh` 自动生成） |
| `DB_NAME` | `.env.core.example`, `.env.example` | PostgreSQL 数据库名 | `src/config/settings.py`, `docker-compose.core.yml` | 启动一次 | 重建 `backend` 容器 | 是（默认 `langalpha`） |
| `DB_SSLMODE` | `.env.core.example`, `.env.example`, `src/config/env.py` | PostgreSQL 连接加密校验级别（内网默认 `disable`，云托管设为 `require`） | `src/config/env.py`, `src/config/settings.py` | 启动一次 | 重建 `backend` 容器 | 是（默认 `disable`） |
| `POSTGRES_CONVERSATION_POOL_MAX` | `.env.example`, `src/config/settings.py` | 业务数据连接池单进程最大连接数 | `src/config/settings.py` | 启动一次 | 重建 `backend` 容器 | 选填（有默认上限） |
| `POSTGRES_CHECKPOINTER_POOL_MAX` | `.env.example`, `src/config/settings.py` | LangGraph 状态检查点连接池单进程最大连接数 | `src/config/settings.py` | 启动一次 | 重建 `backend` 容器 | 选填（有默认上限） |
| `POSTGRES_WRITER_POOL_MAX` | `src/config/settings.py` | 异步流式写库专用连接池最大连接数 | `src/config/settings.py` | 启动一次 | 重建 `backend` 容器 | 选填（有默认上限） |
| `MEMORY_DB_TYPE` | `src/server/app/setup.py` | 独立长期记忆存储数据库类型（未设时复用主库） | `src/server/app/setup.py` | 启动一次 | 重建 `backend` 容器 | 否（默认复用主库） |
| `MEMORY_DB_HOST` | `.env.example`, `src/config/settings.py` | 独立长期记忆数据库主机地址 | `src/config/settings.py` | 启动一次 | 重建 `backend` 容器 | 否 |
| `MEMORY_DB_PORT` | `.env.example`, `src/config/settings.py` | 独立长期记忆数据库端口 | `src/config/settings.py` | 启动一次 | 重建 `backend` 容器 | 否 |
| `MEMORY_DB_NAME` | `.env.example`, `src/config/settings.py` | 独立长期记忆数据库名称 | `src/config/settings.py` | 启动一次 | 重建 `backend` 容器 | 否 |
| `MEMORY_DB_USER` | `.env.example`, `src/config/settings.py` | 独立长期记忆数据库用户名 | `src/config/settings.py` | 启动一次 | 重建 `backend` 容器 | 否 |
| `MEMORY_DB_PASSWORD` | `.env.example`, `src/config/settings.py` | 独立长期记忆数据库密码 | `src/config/settings.py` | 启动一次 | 重建 `backend` 容器 | 否 |

#### A4. Redis / Valkey（兼容 Redis 协议的开源内存数据库）缓存与消息总线（8 项）

| 变量名 | 来源 | 用途 | 谁读取 | 读取时机 | 改动后生效方式 | 核心安装是否需要 |
|---|---|---|---|---|---|---|
| `REDIS_PASSWORD` | `.env.core.example`, `.env.example` | Redis / Valkey 访问密码 | `docker-compose.core.yml`, `scripts/standalone/` | 容器与后端启动一次 | 重建 `redis` 与 `backend` 容器 | 是（`init.sh` 自动生成） |
| `REDIS_URL` | `.env.example`, `docker-compose.core.yml` | 完整 Redis 连接串（含密码与库编号） | `src/config/settings.py`, `src/utils/cache/redis_cache.py` | 启动一次 | 重建 `backend` 容器 | 是（Compose 由 `REDIS_PASSWORD` 拼装） |
| `REDIS_CACHE_ENABLED` | `src/utils/cache/redis_cache.py` | 是否启用业务查询缓存客户端 | `src/utils/cache/redis_cache.py` | 启动一次 | 重建 `backend` 容器 | 选填（默认开启） |
| `REDIS_MAX_CONNECTIONS` | `.env.example`, `src/config/settings.py` | 主 Redis 连接池最大连接数 | `src/config/settings.py` | 启动一次 | 重建 `backend` 容器 | 选填 |
| `REDIS_POOL_TIMEOUT` | `src/config/settings.py` | 获取 Redis 连接超时秒数 | `src/config/settings.py` | 启动一次 | 重建 `backend` 容器 | 选填 |
| `REDIS_PUBSUB_MAX_CONNECTIONS` | `src/config/settings.py` | 发布订阅专用 Redis 连接池上限 | `src/config/settings.py` | 启动一次 | 重建 `backend` 容器 | 选填 |
| `REDIS_STREAM_MAX_CONNECTIONS` | `src/config/settings.py` | SSE 事件流缓冲专用 Redis 连接池上限 | `src/config/settings.py` | 启动一次 | 重建 `backend` 容器 | 选填 |
| `DALTON_VALKEY_IMAGE` | `.env.core.example`, `docker-compose.core.yml` | 核心安装缓存容器镜像地址覆盖（默认 `valkey/valkey:8.1-alpine`） | `docker-compose.core.yml` | 容器编排启动一次 | 执行 `docker compose up -d redis` 重建容器 | 选填 |

#### A5. 对象存储底座（内置 MinIO〔自托管对象存储服务〕、聊天附件、转写存储与可选外部 S3〔通用对象存储协议〕/ R2〔Cloudflare 对象存储服务〕/ 阿里云 OSS，67 项）

> **说明**：独立核心版默认启用编排内置的 MinIO（根凭据由 `init.sh` 自动生成）。后端 `src/utils/storage/s3_client.py:StorageConfig` 通过统一的 **`STORAGE_*`（回退 `AWS_*` / `S3_*`）** 在模块导入期初始化 S3 兼容存储客户端——接入 Cloudflare R2 时配置 `STORAGE_ENDPOINT_URL=https://<account_id>.r2.cloudflarestorage.com`、`STORAGE_REGION=auto`、`STORAGE_ACCESS_KEY_ID`、`STORAGE_SECRET_ACCESS_KEY` 与 `STORAGE_BUCKET_NAME`（表中 `R2_*` 仅为 `.env.example` 样例遗留与桌面发布流水线变量，后端进程通过 `STORAGE_*` 访问 R2）；阿里云对象存储通过 `OSS_*` 初始化。

| 变量名 | 来源 | 用途 | 谁读取 | 读取时机 | 改动后生效方式 | 核心安装是否需要 |
|---|---|---|---|---|---|---|
| `MINIO_ROOT_USER` | `.env.core.example`, `docker-compose.core.yml` | 内置 MinIO 容器管理员账号 | `docker-compose.core.yml`, `scripts/standalone/` | 容器启动一次 | 重建 `minio`、`minio-init` 与 `backend` 容器 | 是（`init.sh` 自动生成） |
| `MINIO_ROOT_PASSWORD` | `.env.core.example`, `docker-compose.core.yml` | 内置 MinIO 容器管理员密码 | `docker-compose.core.yml`, `scripts/standalone/` | 容器启动一次 | 同步更新 MinIO 凭据并重建 `minio` 与 `backend` 容器 | 是（`init.sh` 自动生成） |
| `DALTON_MINIO_IMAGE` | `.env.core.example`, `docker-compose.core.yml` | 内置 MinIO 容器镜像版本覆盖 | `docker-compose.core.yml` | 容器编排启动一次 | 执行 `docker compose up -d minio` 重建容器 | 选填 |
| `DALTON_MINIO_MEM_LIMIT` | `docker-compose.core.yml` | MinIO 容器内存上限 | `docker-compose.core.yml` | 容器编排启动一次 | 执行 `docker compose up -d minio` 重建容器 | 选填 |
| `DALTON_MINIO_PORT` | `docker-compose.dalton.yml` | 开发/Everflow 编排下 MinIO API 宿主机映射端口 | `docker-compose.dalton.yml` | 容器编排启动一次 | 执行 `docker compose up -d minio` 重建容器 | 否（核心版走容器内网） |
| `DALTON_MINIO_CONSOLE_PORT` | `docker-compose.dalton.yml` | MinIO 控制台宿主机映射端口 | `docker-compose.dalton.yml` | 容器编排启动一次 | 执行 `docker compose up -d minio` 重建容器 | 否 |
| `MINIO_API_CORS_ALLOW_ORIGIN` | `docker-compose.dalton.yml` | MinIO 跨域资源共享允许的来源列表 | `docker-compose.dalton.yml` | 容器启动一次 | 重建 `minio` 容器 | 否 |
| `MINIO_API_STALE_UPLOADS_EXPIRY` | `docker-compose.core.yml` | 未完成分片上传自动清理过期时长 | `docker-compose.core.yml` | 容器启动一次 | 重建 `minio` 容器 | 选填（编排内置默认） |
| `MINIO_API_STALE_UPLOADS_CLEANUP_INTERVAL` | `docker-compose.core.yml` | 未完成分片上传巡检清理周期 | `docker-compose.core.yml` | 容器启动一次 | 重建 `minio` 容器 | 选填（编排内置默认） |
| `DALTON_CHAT_UPLOAD_STORAGE_ENDPOINT_URL` | `.env.core.example`, `src/dalton/chat_upload_storage.py` | 聊天大文件上传对象存储服务端点地址 | `src/dalton/chat_upload_storage.py`, `scripts/standalone/` | 每次构造存储客户端（按配置缓存） | 重建 `backend` 容器 | 是（默认指向内置 `http://minio:9000`） |
| `DALTON_CHAT_UPLOAD_STORAGE_SIGNING_ENDPOINT_URL` | `src/dalton/chat_upload_storage.py` | 预签名浏览器直传地址使用的外部端点覆盖 | `src/dalton/chat_upload_storage.py` | 每次签发上传链接时读取 | 重建 `backend` 容器 | 选填 |
| `DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME` | `.env.core.example`, `src/dalton/chat_upload_storage.py` | 聊天附件存储桶名称 | `src/dalton/chat_upload_storage.py`, `docker-compose.core.yml` | 启动初始化桶 + 运行期读取 | 重建 `minio-init` 与 `backend` 容器 | 是（默认 `chat-uploads`） |
| `DALTON_CHAT_UPLOAD_STORAGE_ACCESS_KEY_ID` | `.env.core.example`, `src/dalton/chat_upload_storage.py` | 聊天附件存储访问密钥标识 | `src/dalton/chat_upload_storage.py` | 启动 / 客户端构造时 | 重建 `backend` 容器 | 是（`init.sh` 对齐 MinIO 账号） |
| `DALTON_CHAT_UPLOAD_STORAGE_SECRET_ACCESS_KEY` | `.env.core.example`, `src/dalton/chat_upload_storage.py` | 聊天附件存储访问私钥 | `src/dalton/chat_upload_storage.py` | 启动 / 客户端构造时 | 重建 `backend` 容器 | 是（`init.sh` 对齐 MinIO 密码） |
| `DALTON_CHAT_UPLOAD_STORAGE_REGION` | `.env.core.example`, `src/dalton/chat_upload_storage.py` | 聊天附件对象存储区域名 | `src/dalton/chat_upload_storage.py` | 启动 / 客户端构造时 | 重建 `backend` 容器 | 是（默认 `us-east-1`） |
| `DALTON_CHAT_UPLOAD_STORAGE_ADDRESSING_STYLE` | `.env.core.example`, `src/dalton/chat_upload_storage.py` | S3 寻址风格（MinIO 使用 `path`，云厂商常用 `virtual`） | `src/dalton/chat_upload_storage.py` | 启动 / 客户端构造时 | 重建 `backend` 容器 | 是（默认 `path`） |
| `DALTON_CHAT_UPLOAD_STORAGE_KEY_PREFIX` | `.env.core.example`, `src/dalton/chat_upload_storage.py` | 聊天上传对象键名前缀 | `src/dalton/chat_upload_storage.py` | 每次生成对象键时读取 | 重建 `backend` 容器 | 是（默认 `chat-uploads`） |
| `DALTON_CHAT_UPLOAD_CLEANUP_ENABLED` | `src/dalton/settings.py` | 是否启用后台过期聊天上传对象回收任务 | `src/dalton/settings.py`, `src/dalton/services/chat_uploads.py` | 启动一次 | 重建 `backend` 容器 | 选填（默认开启） |
| `DALTON_WIDGET_SSR_ENABLED` | `src/dalton/settings.py` | 是否在服务端用 Chromium 预先渲染校验对话里的可视化小组件（默认关闭，与 `widget_render.enabled` 配置等效） | `src/dalton/settings.py:is_widget_ssr_enabled` | 每次渲染校验时读取 | 重建 `backend` 容器 | 选填（默认关闭） |
| `DALTON_CHAT_UPLOAD_PART_IDLE_TIMEOUT_S` | `src/dalton/settings.py` | 单分片流式转发空闲超时秒数 | `src/dalton/settings.py` | 每次上传分片读取 | 重建 `backend` 容器 | 选填 |
| `DALTON_CHAT_UPLOAD_PART_TOTAL_TIMEOUT_S` | `src/dalton/settings.py` | 单分片上传总耗时上限秒数 | `src/dalton/settings.py` | 每次上传分片读取 | 重建 `backend` 容器 | 选填 |
| `AWS_ACCESS_KEY_ID` | `.env.example`, `src/utils/storage/s3_client.py` | 通用 AWS S3 对象存储访问密钥 ID（`STORAGE_ACCESS_KEY_ID` 的兼容回退） | `src/utils/storage/s3_client.py` | 启动导入一次 | 重建 `backend` 容器 | 选填（核心版默认用内置 MinIO） |
| `AWS_SECRET_ACCESS_KEY` | `.env.example`, `src/utils/storage/s3_client.py` | 通用 AWS S3 对象存储访问私钥（`STORAGE_SECRET_ACCESS_KEY` 的兼容回退） | `src/utils/storage/s3_client.py` | 启动导入一次 | 重建 `backend` 容器 | 选填 |
| `S3_BUCKET_NAME` | `.env.example`, `src/utils/storage/s3_client.py` | 通用 S3 存储桶名称（`STORAGE_BUCKET_NAME` 的兼容回退） | `src/utils/storage/s3_client.py`, `transcription_service` | 启动导入一次 | 重建 `backend` 容器 | 选填 |
| `S3_REGION` | `.env.example`, `src/utils/storage/s3_client.py` | 通用 S3 区域标识（`STORAGE_REGION` 的兼容回退） | `src/utils/storage/s3_client.py` | 启动导入一次 | 重建 `backend` 容器 | 选填 |
| `S3_ENDPOINT_URL` | `src/utils/storage/s3_client.py`, `worker_base.py` | S3 兼容服务端点覆盖（`STORAGE_ENDPOINT_URL` 的兼容回退） | `src/utils/storage/s3_client.py`, `worker_base.py` | 启动导入一次 | 重建对应服务容器 | 选填 |
| `S3_PUBLIC_URL_BASE` | `.env.example`, `src/utils/storage/s3_client.py` | 通用 S3 公开读取基础地址（`STORAGE_PUBLIC_URL_BASE` 的兼容回退） | `src/utils/storage/s3_client.py` | 启动导入一次 | 重建 `backend` 容器 | 选填 |
| `STORAGE_ENDPOINT_URL` | `.env.example`, `src/utils/storage/s3_client.py` | 统一 S3 兼容对象存储端点（核心版指向内置 MinIO；Cloudflare R2 填 `https://<account_id>.r2.cloudflarestorage.com`） | `src/utils/storage/s3_client.py`, `scripts/standalone/` | 启动导入一次 | 重建 `backend` 容器 | 选填（Compose 自动注入或替换云存储时填） |
| `STORAGE_BROWSER_ENDPOINT_URL` | `.env.example`, `src/utils/storage/s3_client.py` | 浏览器预签名直传使用的外部对象存储端点 | `src/utils/storage/s3_client.py` | 启动导入一次 | 重建 `backend` 容器 | 选填 |
| `STORAGE_ADDRESSING_STYLE` | `.env.example`, `src/utils/storage/s3_client.py` | 统一对象存储寻址模式（MinIO 填 `path`，S3 / R2 用默认 `virtual`） | `src/utils/storage/s3_client.py` | 启动导入一次 | 重建 `backend` 容器 | 选填 |
| `STORAGE_KEY_PREFIX` | `.env.example`, `src/utils/storage/s3_client.py` | 统一对象存储键前缀 | `src/utils/storage/s3_client.py` | 启动导入一次 | 重建 `backend` 容器 | 选填 |
| `STORAGE_BLOB_TRANSFER` | `.env.example`, `src/config/settings.py` | 沙箱大文件同步是否经对象存储中转 | `src/config/settings.py` | 启动一次 | 重建 `backend` 容器 | 选填 |
| `STORAGE_BROWSER_UPLOADS` | `.env.example`, `src/config/settings.py` | 是否开启浏览器直传对象存储模式 | `src/config/settings.py` | 启动一次 | 重建 `backend` 容器 | 选填 |
| `STORAGE_BUCKET_NAME` | `src/utils/storage/s3_client.py`, `worker_base.py` | 统一 S3 / R2 / MinIO 对象存储桶名称主变量 | `src/utils/storage/s3_client.py`, `worker_base.py` | 启动导入一次 | 重建 `backend` 容器 | 选填 |
| `STORAGE_ACCESS_KEY_ID` | `src/utils/storage/s3_client.py`, `worker_base.py` | 统一 S3 / R2 / MinIO 对象存储访问密钥 ID 主变量 | `src/utils/storage/s3_client.py`, `worker_base.py` | 启动导入一次 | 重建 `backend` 容器 | 选填 |
| `STORAGE_SECRET_ACCESS_KEY` | `src/utils/storage/s3_client.py`, `worker_base.py` | 统一 S3 / R2 / MinIO 对象存储访问私钥主变量 | `src/utils/storage/s3_client.py`, `worker_base.py` | 启动导入一次 | 重建 `backend` 容器 | 选填 |
| `STORAGE_REGION` | `src/utils/storage/s3_client.py`, `worker_base.py` | 统一对象存储区域名（Cloudflare R2 填 `auto`） | `src/utils/storage/s3_client.py`, `worker_base.py` | 启动导入一次 | 重建 `backend` 容器 | 选填 |
| `STORAGE_PUBLIC_URL_BASE` | `src/utils/storage/s3_client.py` | 统一对象存储公开读取根地址 | `src/utils/storage/s3_client.py` | 启动导入一次 | 重建 `backend` 容器 | 选填 |
| `R2_ACCOUNT_ID` | `.env.example`, `scripts/configure.sh` | `.env.example` 历史样例遗留的 Cloudflare R2 账户标识（后端运行期通过 `STORAGE_ENDPOINT_URL` 连接 R2） | `scripts/configure.sh`（向导提示） | 仅配置向导引用 | 接入 R2 时改填 `STORAGE_*` 并重建 `backend` 容器 | 否（样例遗留） |
| `R2_ACCESS_KEY_ID` | `.env.example`, `.github/workflows/desktop-release.yml` | `.env.example` 样例遗留与桌面端发布流水线上传安装包使用的 R2 密钥 ID（后端运行期改用 `STORAGE_ACCESS_KEY_ID`） | `.github/workflows/desktop-release.yml` | 发布流水线执行期 | 下次运行发布流水线生效（后端存储用 `STORAGE_*`） | 否（样例遗留 / 发布流水线） |
| `R2_SECRET_ACCESS_KEY` | `.env.example`, `.github/workflows/desktop-release.yml` | `.env.example` 样例遗留与桌面端发布流水线上传安装包使用的 R2 私钥（后端运行期改用 `STORAGE_SECRET_ACCESS_KEY`） | `.github/workflows/desktop-release.yml` | 发布流水线执行期 | 下次运行发布流水线生效（后端存储用 `STORAGE_*`） | 否（样例遗留 / 发布流水线） |
| `R2_BUCKET_NAME` | `.env.example`, `scripts/standalone/backup.sh` | `.env.example` 样例遗留与备份配置清单扫描名录项（后端运行期改用 `STORAGE_BUCKET_NAME`） | `scripts/standalone/backup.sh`（元数据扫描） | 备份脚本执行期 | 后端存储用 `STORAGE_BUCKET_NAME` | 否（样例遗留） |
| `R2_PUBLIC_URL_BASE` | `.env.example` | `.env.example` 样例遗留的 R2 公开访问域名（后端运行期改用 `STORAGE_PUBLIC_URL_BASE`） | 仅 `.env.example` 样例注释 | 运行期无直接读取 | 后端存储用 `STORAGE_PUBLIC_URL_BASE` | 否（样例遗留） |
| `OSS_ACCESS_KEY_ID` | `.env.example`, `src/utils/storage/oss_uploader.py` | 阿里云对象存储访问密钥 ID | `src/utils/storage/oss_uploader.py` | 启动导入一次 | 重建 `backend` 容器 | 否 |
| `OSS_ACCESS_KEY_SECRET` | `.env.example`, `src/utils/storage/oss_uploader.py` | 阿里云对象存储访问私钥 | `src/utils/storage/oss_uploader.py` | 启动导入一次 | 重建 `backend` 容器 | 否 |
| `OSS_BUCKET_NAME` | `.env.example`, `src/utils/storage/oss_uploader.py` | 阿里云对象存储桶名称 | `src/utils/storage/oss_uploader.py` | 启动导入一次 | 重建 `backend` 容器 | 否 |
| `OSS_REGION` | `.env.example`, `src/utils/storage/oss_uploader.py` | 阿里云对象存储地域标识 | `src/utils/storage/oss_uploader.py` | 启动导入一次 | 重建 `backend` 容器 | 否 |
| `OSS_ENDPOINT` | `.env.example`, `src/utils/storage/oss_uploader.py` | 阿里云对象存储服务端点 | `src/utils/storage/oss_uploader.py` | 启动导入一次 | 重建 `backend` 容器 | 否 |
| `DALTON_ASR_STORAGE_ENDPOINT_URL` | `.env.core.example`, `src/dalton/transcription_storage.py` | 语音转写音频对象存储端点（核心版默认复用内置 MinIO） | `src/dalton/transcription_storage.py`, `transcription_service` | 每次检查能力或发起转写时读取 | 重建 `backend` 与 `transcription` 容器 | 选填（部署转写底座时配置） |
| `DALTON_ASR_STORAGE_BUCKET_NAME` | `.env.core.example`, `src/dalton/transcription_storage.py` | 语音转写音频存储桶名称 | `src/dalton/transcription_storage.py`, `transcription_service` | 每次检查能力或发起转写时读取 | 重建 `backend` 与 `transcription` 容器 | 选填 |
| `DALTON_ASR_STORAGE_ACCESS_KEY_ID` | `.env.core.example`, `src/dalton/transcription_storage.py` | 语音转写音频存储访问密钥 ID | `src/dalton/transcription_storage.py`, `transcription_service` | 每次检查能力或发起转写时读取 | 重建 `backend` 与 `transcription` 容器 | 选填 |
| `DALTON_ASR_STORAGE_SECRET_ACCESS_KEY` | `.env.core.example`, `src/dalton/transcription_storage.py` | 语音转写音频存储访问私钥 | `src/dalton/transcription_storage.py`, `transcription_service` | 每次检查能力或发起转写时读取 | 重建 `backend` 与 `transcription` 容器 | 选填 |
| `DALTON_ASR_STORAGE_REGION` | `.env.core.example`, `src/dalton/transcription_storage.py` | 语音转写音频存储区域名 | `src/dalton/transcription_storage.py`, `transcription_service` | 启动 / 客户端构造时 | 重建 `backend` 与 `transcription` 容器 | 选填 |
| `DALTON_ASR_STORAGE_ADDRESSING_STYLE` | `.env.core.example`, `src/dalton/transcription_storage.py` | 语音转写存储寻址模式（`path` / `virtual`） | `src/dalton/transcription_storage.py`, `transcription_service` | 启动 / 客户端构造时 | 重建 `backend` 与 `transcription` 容器 | 选填 |
| `DALTON_ASR_STORAGE_KEY_PREFIX` | `src/dalton/transcription_service/worker_base.py` | 语音转写对象键前缀 | `src/dalton/transcription_service/worker_base.py` | 启动一次 | 重建 `transcription` 容器 | 选填 |
| `DALTON_TRANSCRIPTION_S3_PUBLIC_ENDPOINT` | `.env.core.example`, `src/dalton/transcription_storage.py` | 语音转写音频供沙箱直传或外部 ASR（自动语音识别）服务访问的签名端点覆盖 | `src/dalton/transcription_storage.py`, `src/dalton/services/transcriptions.py` | 每次签发上传或拉取链接时读取 | 重建 `backend` 容器 | 选填 |
| `DALTON_ASR_STORAGE_SIGNING_ENDPOINT_URL` | `.env.core.example`, `src/dalton/transcription_storage.py` | `DALTON_TRANSCRIPTION_S3_PUBLIC_ENDPOINT` 的历史兼容别名 | `src/dalton/transcription_storage.py` | 每次签发链接时读取 | 重建 `backend` 容器 | 否（保留 `.env` 兼容） |
| `STORAGE_MAX_UPLOAD_SIZE` | `src/utils/storage/s3_client.py` | 通用 S3 客户端单次默认最大上传字节数（默认 10 MiB） | `src/utils/storage/s3_client.py` | 启动导入一次 | 重建 `backend` 容器 | 选填 |
| `STORAGE_CONNECT_TIMEOUT_S` | `src/utils/storage/s3_client.py` | 通用 S3 客户端连接超时秒数（默认 `5`） | `src/utils/storage/s3_client.py` | 启动导入一次 | 重建 `backend` 容器 | 选填 |
| `STORAGE_READ_TIMEOUT_S` | `src/utils/storage/s3_client.py` | 通用 S3 客户端完整读取超时秒数（默认 `30`） | `src/utils/storage/s3_client.py` | 启动导入一次 | 重建 `backend` 容器 | 选填 |
| `STORAGE_RANGE_READ_TIMEOUT_S` | `src/utils/storage/s3_client.py` | 通用 S3 客户端小分片范围读取超时秒数（默认 `5`） | `src/utils/storage/s3_client.py` | 启动导入一次 | 重建 `backend` 容器 | 选填 |
| `STORAGE_MAX_POOL_CONNECTIONS` | `src/utils/storage/s3_client.py` | 通用 S3 客户端底层连接池上限（默认 `32`） | `src/utils/storage/s3_client.py` | 启动导入一次 | 重建 `backend` 容器 | 选填 |
| `STORAGE_DEFAULT_IMAGE_PREFIX` | `src/utils/storage/s3_client.py` | 通用 S3 导出图片默认对象键前缀（默认 `images/`） | `src/utils/storage/s3_client.py` | 启动导入一次 | 重建 `backend` 容器 | 选填 |
| `STORAGE_DEFAULT_CHART_PREFIX` | `src/utils/storage/s3_client.py` | 通用 S3 图表快照默认对象键前缀（默认 `charts/`） | `src/utils/storage/s3_client.py` | 启动导入一次 | 重建 `backend` 容器 | 选填 |
| `OSS_MAX_UPLOAD_SIZE` | `src/utils/storage/oss_uploader.py` | 阿里云 OSS 客户端单次默认最大上传字节数 | `src/utils/storage/oss_uploader.py` | 启动导入一次 | 重建 `backend` 容器 | 否 |
| `OSS_DEFAULT_IMAGE_PREFIX` | `src/utils/storage/oss_uploader.py` | 阿里云 OSS 导出图片默认对象键前缀 | `src/utils/storage/oss_uploader.py` | 启动导入一次 | 重建 `backend` 容器 | 否 |
| `OSS_DEFAULT_CHART_PREFIX` | `src/utils/storage/oss_uploader.py` | 阿里云 OSS 图表快照默认对象键前缀 | `src/utils/storage/oss_uploader.py` | 启动导入一次 | 重建 `backend` 容器 | 否 |

#### A6. 沙箱运行时、出站中继、SSH（安全外壳远程登录协议）网关、独立服务连接与容器编排（101 项）

| 变量名 | 来源 | 用途 | 谁读取 | 读取时机 | 改动后生效方式 | 核心安装是否需要 |
|---|---|---|---|---|---|---|
| `COMPOSE_FILE` | `.env.core.example` | 指定 Docker（容器运行时引擎）Compose 默认读取的编排文件名 | `docker compose` CLI、运维脚本 | 每次执行 `docker compose` 命令时读取 | 下次执行编排命令生效 | 是（`init.sh` 写入 `docker-compose.core.yml`） |
| `COMPOSE_PROFILES` | `.env.example` | 指定默认激活的可选容器组（如 `transcription`、`ssh-gateway`） | `docker compose` CLI | 每次执行编排命令时读取 | 执行 `docker compose up -d` | 选填 |
| `COMPOSE_PROJECT_NAME` | `.env.core.example` | Docker Compose 项目命名空间前缀 | `docker compose` CLI、`scripts/standalone/` | 每次执行编排命令时读取 | 重建整套容器栈生效 | 是（`init.sh` 默认按目录名推导） |
| `DALTON_CORE_INTERNAL_SUBNET` | `.env.core.example`, `docker-compose.core.yml` | 核心安装内部隔离桥接网络网段（防止与宿主机内网冲突） | `docker-compose.core.yml` | 首次创建 Docker 网络时读取 | 重建 Docker 网络与容器栈 | 是（默认 `172.31.250.0/24`） |
| `DALTON_TRUSTED_PROXY_HOPS` | `.env.core.example`, `.env.example`, `src/dalton/settings.py` | 后端解析真实客户端 IP 时信任的反向代理跳数 | `src/dalton/settings.py`, `src/server/utils/` | 每次请求解析客户端地址时读取 | 重建 `backend` 容器 | 是（核心版经 `edge` 默认 `1`） |
| `DALTON_TRUSTED_PROXIES` | `.env.example`, `src/dalton/settings.py` | 受信任反向代理网段白名单列表 | `src/dalton/settings.py` | 每次请求解析客户端地址时读取 | 重建 `backend` 容器 | 选填（核心版由网段自动推导） |
| `BACKEND_WORKERS` | `.env.core.example`, `docker-compose.core.yml` | 后端 Uvicorn（Python 异步网页服务器）工作进程并发数 | `docker-compose.core.yml` | 容器启动一次 | 重建 `backend` 容器 | 是（默认 `2`） |
| `LANGALPHA_WORKERS` | `src/server/app/setup.py` | 应用内部感知当前多进程工作器数量的环境变量 | `src/server/app/setup.py` | 启动一次 | 重建 `backend` 容器 | 选填（与 `BACKEND_WORKERS` 联动） |
| `BACKEND_PORT` | `docker-compose.dalton.yml`, `docker-compose.yml` | 开发或双容器编排下后端映射宿主机端口 | `docker-compose.yml`, `docker-compose.dalton.yml` | 容器编排启动一次 | 执行 `docker compose up -d backend` 重建容器 | 否（核心版仅暴露 `edge`） |
| `FRONTEND_PORT` | `docker-compose.dalton.yml`, `docker-compose.yml` | 开发或双容器编排下前端映射宿主机端口 | `docker-compose.yml`, `docker-compose.dalton.yml` | 容器编排启动一次 | 执行 `docker compose up -d frontend` 重建容器 | 否 |
| `PG_HOST_PORT` | `docker-compose.yml` | 开发编排下 PostgreSQL 宿主机映射端口 | `docker-compose.yml` | 容器编排启动一次 | 执行 `docker compose up -d postgres` 重建容器 | 否 |
| `REDIS_HOST_PORT` | `docker-compose.yml` | 开发编排下 Redis 宿主机映射端口 | `docker-compose.yml` | 容器编排启动一次 | 执行 `docker compose up -d redis` 重建容器 | 否 |
| `DOCKER_HOST_SOCKET` | `.env.core.example`, `.env.example` | 宿主机 Docker 守护进程套接字路径（供沙箱管理使用） | `docker-compose.core.yml`, `docker-compose.yml` | 容器编排启动一次 | 执行 `docker compose up -d backend` 重建容器 | 是（默认 `/var/run/docker.sock`） |
| `SANDBOX_DOCKER_NETWORK` | `.env.core.example`, `docker-compose.core.yml` | 新建本地 Docker 工作区沙箱所挂载的专用隔离网络名 | `docker-compose.core.yml`, `src/ptc_agent/config/` | 启动一次 / 创建沙箱时 | 重建 `backend` 与工作区沙箱容器 | 是（`init.sh` 按项目名写入 `<project>_sandbox`） |
| `DOCKER_SANDBOX_IMAGE` | `src/ptc_agent/config/utils.py` | 本地 Docker 沙箱容器使用的镜像名覆盖 | `src/ptc_agent/config/utils.py` | 启动加载配置时 | 重建 `backend` 与工作区沙箱容器 | 选填（默认 `langalpha-sandbox:latest`） |
| `DOCKER_SANDBOX_DEV_MODE` | `src/ptc_agent/config/utils.py` | 沙箱开发挂载模式（将宿主机源码挂入沙箱免重建） | `src/ptc_agent/config/utils.py` | 启动加载配置时 | 重建 `backend` 容器 | 否（仅本地开发用） |
| `DOCKER_SANDBOX_HOST_DIR` | `src/ptc_agent/config/utils.py` | 沙箱开发模式下宿主机仓库根目录路径 | `src/ptc_agent/config/utils.py` | 启动加载配置时 | 重建 `backend` 容器 | 否 |
| `DOCKER_SANDBOX_VOLUMES` | `src/ptc_agent/config/utils.py` | 附加挂载进本地 Docker 沙箱的额外卷声明 | `src/ptc_agent/config/utils.py` | 启动加载配置时 | 重建 `backend` 与工作区沙箱容器 | 否 |
| `LANGALPHA_DOCKER_COMPUTERS` | `src/ptc_agent/config/core.py` | 强制开启或关闭本地 Docker 计算机提供商 | `src/ptc_agent/config/core.py` | 启动加载配置时 | 重建 `backend` 容器 | 选填 |
| `SERVER_SANDBOX_URL` | `.env.core.example`, `.env.example`, `src/config/env.py` | 沙箱访问本服务端（受控出站中继、LiveFS 与大文件下载中继）的内部根地址（原 `EGRESS_RELAY_BASE_URL`） | `src/config/env.py`, `docker-compose.core.yml`, `src/dalton/services/chat_uploads.py` | 启动一次 | 重建 `backend` 容器 | 是（核心编排默认 `http://backend:8000`） |
| `SERVER_LOOPBACK_URL` | `.env.example`, `src/config/env.py` | 服务端进程内回环调用自身（幕僚长跨线程派活、通知回合、出站中继回环与 PDF 渲染）的本机基准地址（原 `GINLIXFLOW_BASE_URL` / `EGRESS_RELAY_LOOPBACK_URL` / `PDF_RENDER_INTERNAL_BASE`） | `src/config/env.py`, `src/tools/secretary/dispatch.py`, `src/server/services/report_back/notify_turn.py` | 启动一次 | 重建 `backend` 容器 | 选填（默认取本机监听地址） |
| `PREVIEW_PROXY_BASE_URL` | `.env.example`, `src/config/env.py` | 沙箱内网页服务与远程浏览器预览反向代理根地址 | `src/config/env.py`, `src/server/services/browser_view.py` | 启动一次 | 重建 `backend` 容器 | 选填（核心版由边缘同源承载） |
| `PREVIEW_PROXY_FRAME_ANCESTORS` | `.env.example`, `src/config/env.py` | 预览内嵌框架允许的父页面 CSP（内容安全策略）来源列表 | `src/config/env.py` | 启动一次 | 重建 `backend` 容器 | 选填 |
| `CRAWL_SERVICE_PORT` | `src/dalton/crawl_service/__main__.py` | 独立网页渲染抓取微服务监听端口 | `src/dalton/crawl_service/__main__.py` | 容器启动一次 | 重建 `crawler` 容器 | 选填（默认端口内置） |
| `SSH_GATEWAY_ADDRESS` | `.env.example`, `src/server/ssh_gateway/` | 后端连接 SSH 反向隧道网关的内部地址（启用自带机器反向连接） | `src/config/settings.py`, `src/server/ssh_gateway/` | 启动一次 | 重建 `backend` 与 `ssh-gateway` 容器 | 选填（启用自带机器隧道时配置） |
| `SSH_GATEWAY_PUBLIC_ADDRESS` | `.env.example`, `src/server/ssh_gateway/` | 用户桌面端 `langalpha-helper` 外呼连接的公网网关地址 | `src/server/ssh_gateway/` | 启动一次 | 重建 `backend` 与 `ssh-gateway` 容器 | 选填 |
| `SSH_GATEWAY_LISTEN` | `.env.example`, `src/server/ssh_gateway/` | SSH 隧道网关外部客户端监听地址与端口 | `src/server/ssh_gateway/` | 容器启动一次 | 重建 `ssh-gateway` 容器 | 选填 |
| `SSH_GATEWAY_DIAL_LISTEN` | `.env.example`, `src/server/ssh_gateway/` | SSH 隧道网关供后端回拨的内部监听地址 | `src/server/ssh_gateway/` | 容器启动一次 | 重建 `ssh-gateway` 容器 | 选填 |
| `SSH_GATEWAY_PORT` | `.env.example`, `docker-compose.yml` | SSH 隧道网关宿主机暴露端口 | `docker-compose.yml` | 容器编排启动一次 | 执行 `docker compose up -d ssh-gateway` 重建容器 | 选填 |
| `SSH_GATEWAY_DB_POOL_MAX` | `.env.example`, `docker-compose.core.yml` | SSH 隧道网关专用数据库连接池上限 | `src/server/ssh_gateway/` | 容器启动一次 | 重建 `ssh-gateway` 容器 | 选填 |
| `SSH_GATEWAY_MEM_LIMIT` | `.env.example`, `docker-compose.yml` | SSH 隧道网关容器内存上限 | `docker-compose.yml` | 容器编排启动一次 | 执行 `docker compose up -d ssh-gateway` 重建容器 | 选填 |
| `DALTON_TRANSCRIPTION_SERVICE_URL` | `.env.core.example`, `src/dalton/settings.py` | 独立语音转写容器内部服务地址 | `src/dalton/settings.py`, `src/dalton/services/transcriptions.py` | 每次发起转写时读取 | 重建 `backend` 容器 | 选填（核心编排默认 `http://transcription:8965`） |
| `DALTON_TRANSCRIPTION_HOST` | `src/dalton/transcription_service/app.py` | 语音转写服务监听网卡地址 | `src/dalton/transcription_service/app.py` | 容器启动一次 | 重建 `transcription` 容器 | 选填 |
| `DALTON_TRANSCRIPTION_PORT` | `src/dalton/settings.py`, `transcription_service/app.py` | 语音转写服务监听端口 | `src/dalton/settings.py`, `transcription_service/app.py` | 容器启动一次 | 重建 `transcription` 容器 | 选填（核心编排为 `8965`） |
| `DALTON_TRANSCRIPTION_RECONCILE_ENABLED` | `src/dalton/services/transcriptions.py` | 是否启用转写任务后台状态对账协程 | `src/dalton/services/transcriptions.py` | 启动一次 | 重建 `backend` 容器 | 选填 |
| `DALTON_TRANSCRIPTION_SHUTDOWN_GRACE_S` | `src/dalton/transcription_service/app.py` | 转写容器优雅停机等待秒数 | `src/dalton/transcription_service/app.py` | 容器启动一次 | 重建 `transcription` 容器 | 选填 |
| `DALTON_ASR_WORKER_MODE` | `src/dalton/transcription_service/app.py` | 转写工作器驱动选择（核心版为 `whisper`，Everflow 可选 `seed`） | `src/dalton/transcription_service/app.py` | 容器启动一次 | 重建 `transcription` 容器 | 选填（核心版默认 `whisper`） |
| `BUILD_GIT_SHA` | `.env.core.example`, `docker-compose.core.yml` | 构建镜像时注入的代码提交哈希标识 | `docker-compose.core.yml`, `scripts/standalone/` | 镜像构建期 / 容器启动 | 重新构建镜像并重建容器 | 是（`init.sh` / 打包脚本自动写入） |
| `BUILD_GIT_DIRTY` | `.env.core.example`, `docker-compose.core.yml` | 构建镜像时工作树是否含未提交改动标记 | `docker-compose.core.yml`, `scripts/standalone/` | 镜像构建期 | 重新构建镜像并重建容器 | 是（自动写入） |
| `LANGALPHA_BUILD_SHA` | `src/observability/langsmith_run.py`, `deploy/` | 运行期可观测性追踪标记的服务构建版本号 | `src/observability/langsmith_run.py` | 启动一次 | 重新构建镜像并重建 `backend` 容器 | 选填（构建期自动注入） |
| `INSTALL_BROWSER_CRAWLER` | `.env.core.example`, `docker-compose.core.yml` | 构建后端镜像时是否安装无头浏览器抓取依赖 | `docker-compose.core.yml`, `Dockerfile` | 镜像构建期 | 重新构建 `backend` 镜像并重建容器 | 是（默认 `false` 精简体积） |
| `INSTALL_AGENT_BROWSER` | `Dockerfile.sandbox` | 构建沙箱镜像时是否内置 `agent-browser` 与浏览器引擎 | `Dockerfile.sandbox` | 沙箱镜像构建期 | 重新构建沙箱镜像并重建沙箱 | 选填（核心安装默认 `0`） |
| `INSTALL_OBSERVABILITY` | `docker-compose.core.yml`, `docker-compose.yml` | 构建后端镜像时是否安装 OpenTelemetry（开源可观测性遥测框架）依赖包 | `docker-compose.core.yml`, `Dockerfile` | 镜像构建期 | 重新构建 `backend` 镜像并重建容器 | 选填 |
| `INSTALL_CLAUDE_CODE` | `docker-compose.yml` | 构建镜像时是否预装 Claude Code 命令行运行时 | `docker-compose.yml`, `Dockerfile` | 镜像构建期 | 重新构建镜像并重建容器 | 选填 |
| `DALTON_BACKEND_IMAGE` | `docker-compose.core.yml`, `scripts/standalone/upgrade.sh` | 核心安装预构建后端镜像名称与标签覆盖 | `docker-compose.core.yml`, `upgrade.sh` | 编排启动 / 升级时 | 执行 `upgrade.sh` 或 `docker compose up -d` 重建容器 | 选填 |
| `DALTON_EDGE_IMAGE` | `docker-compose.core.yml`, `scripts/standalone/upgrade.sh` | 核心安装预构建边缘前端网关镜像名称与标签覆盖 | `docker-compose.core.yml`, `upgrade.sh` | 编排启动 / 升级时 | 执行 `upgrade.sh` 或 `docker compose up -d` 重建容器 | 选填 |
| `DALTON_CRAWLER_IMAGE` | `scripts/standalone/upgrade.sh` | 核心安装可选抓取服务镜像名称覆盖 | `scripts/standalone/upgrade.sh` | 升级脚本执行时 | 执行 `upgrade.sh` | 选填 |
| `DOCS_SITE_ORIGIN` | `deploy/standalone/Dockerfile.edge`, `docs-site/astro.config.mjs` | 构建 `/help` 帮助站静态站点时的站点根域名 | `Dockerfile.edge`, `docs-site/astro.config.mjs` | `edge` 镜像构建期 | 重新构建 `edge` 镜像并重建容器 | 选填（默认由 `PUBLIC_APP_URL` 推导） |
| `DOCS_PROFILE` | `docs-site/src/integrations/profile-filter.mjs` | 构建 `/help` 帮助站时显式指定过滤档位（`core` / `everflow`） | `docs-site/src/integrations/profile-filter.mjs` | `edge` 镜像构建期 | 重新构建 `edge` 镜像并重建容器 | 选填（与 `DALTON_PROFILE` 对齐） |
| `DALTON_FRONTEND_URL` | `docs-site/astro.config.mjs` | 帮助站顶部「返回应用」按钮跳转地址覆盖 | `docs-site/astro.config.mjs` | 帮助站构建期 | 重新构建 `edge` 镜像并重建容器 | 选填 |
| `FRONTEND_URL` | `docs-site/astro.config.mjs` | `DALTON_FRONTEND_URL` 的兼容回退变量 | `docs-site/astro.config.mjs` | 帮助站构建期 | 重新构建 `edge` 镜像并重建容器 | 选填 |
| `DALTON_BACKUP_PASSPHRASE_FILE` | `scripts/standalone/backup.sh`, `restore.sh` | 独立核心备份归档对称加密口令文件路径 | `scripts/standalone/backup.sh`, `restore.sh` | 每次执行备份或恢复脚本时 | 下次执行脚本生效 | 选填（生产备份强烈推荐配置） |
| `DALTON_HEALTH_TOKEN` | `scripts/standalone/upgrade.sh` | 升级脚本轮询详细健康检查端点的可选鉴权令牌 | `scripts/standalone/upgrade.sh` | 执行升级脚本时 | 下次执行脚本生效 | 选填 |
| `EVENT_LOG_DIR` | `.env.example` | 结构化事件文件落盘目录路径 | `src/observability/` | 启动一次 | 重建 `backend` 容器 | 选填 |
| `EVENT_LOG_KEEP_DAYS` | `.env.example` | 本地事件日志文件保留天数 | `src/observability/` | 启动一次 | 重建 `backend` 容器 | 选填 |
| `RECOVERY_SCAN_INTERVAL` | `src/config/settings.py` | 后台中断回合恢复扫描间隔秒数 | `src/config/settings.py` | 启动一次 | 重建 `backend` 容器 | 选填 |
| `DALTON_SCRYPT_MAX_WORKERS` | `src/dalton/auth/passwords.py` | 本地密码哈希计算专用线程池并发上限（防登录风暴占满事件循环） | `src/dalton/auth/passwords.py` | 启动一次 | 重建 `backend` 容器 | 选填 |
| `DALTON_SCRYPT_MAX_QUEUE` | `src/dalton/auth/passwords.py` | 本地密码哈希排队等待上限 | `src/dalton/auth/passwords.py` | 启动一次 | 重建 `backend` 容器 | 选填 |
| `DALTON_INVITE_RATE_LIMIT_PER_MINUTE` | `src/dalton/invites.py` | 邀请链接兑换接口每分钟限流阈值 | `src/dalton/invites.py` | 每次请求核验 | 重建 `backend` 容器 | 选填 |
| `DALTON_SSE_SESSION_RECHECK_SECONDS` | `src/dalton/auth/dispatch.py` | 长时 SSE 流式响应期间重验会话未吊销的周期秒数 | `src/dalton/auth/dispatch.py` | 启动一次 | 重建 `backend` 容器 | 选填 |
| `DALTON_WS_SESSION_RECHECK_SECONDS` | `src/dalton/auth/dispatch.py` | WebSocket 连接期间重验会话有效性的周期秒数 | `src/dalton/auth/dispatch.py` | 启动一次 | 重建 `backend` 容器 | 选填 |
| `DALTON_HEAVY_SUBPROCESS_LIMIT` | `src/dalton/heavy_compute.py` | 后端重型文档解析子进程并发信号量上限 | `src/dalton/heavy_compute.py` | 启动一次 | 重建 `backend` 容器 | 选填 |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | `src/observability/otel.py` | OpenTelemetry 链路追踪上报接收地址 | `src/observability/otel.py` | 启动一次 | 重建 `backend` 容器 | 选填 |
| `OTEL_EXPORTER_OTLP_PROTOCOL` | `src/observability/otel.py` | OpenTelemetry 导出传输协议（`grpc` 或 `http/protobuf`） | `src/observability/otel.py` | 启动一次 | 重建 `backend` 容器 | 选填 |
| `OTEL_SERVICE_NAME` | `src/observability/otel.py` | OpenTelemetry 上报服务标识名 | `src/observability/otel.py` | 启动一次 | 重建 `backend` 容器 | 选填 |
| `OBSERVABILITY_HASH_IDS` | `src/observability/tracing.py` | 是否在遥测标签中对用户 ID 执行单向哈希脱敏 | `src/observability/tracing.py` | 启动一次 | 重建 `backend` 容器 | 选填 |
| `SSL_CERT_FILE` | `src/server/app/setup.py` | 企业私有根证书路径（供 Python 出站客户端信任自签网关） | `src/server/app/setup.py`, `httpx` | 启动一次 | 重建 `backend` 容器 | 选填 |
| `REQUESTS_CA_BUNDLE` | `src/server/app/setup.py` | 同步 HTTP（超文本传输协议）库根证书束路径 | `src/server/app/setup.py`, `requests` | 启动一次 | 重建 `backend` 容器 | 选填 |
| `CHANNEL_GATEWAY_URL` | `.env.example`, `src/config/env.py`, `src/dalton/settings.py` | 后端向 `dalton-channel-gateway` 投递消息与通知的受信内部服务地址（请求携带 `X-Service-Token: INTERNAL_SERVICE_TOKEN`，固定由运维在环境层管理以隔离令牌去向） | `src/config/env.py`, `src/dalton/settings.py`, `src/tools/messaging/tools.py` | 启动一次 / 通知投递时读取 | 重建 `backend` 容器 | 按需（部署渠道网关服务时在 `.env` 或编排配置） |
| `GATEWAY_HOST` | `channel-gateway/src/config.ts` | 渠道网关本地 HTTP 管理与回调监听地址（固定校验为 `127.0.0.1`） | `integrations/dalton-channel-gateway` | 网关进程启动一次 | 重建 `channel-gateway` 容器或重启宿主机网关守护进程 | 否（内置默认 `127.0.0.1`） |
| `GATEWAY_PORT` | `channel-gateway/src/config.ts`, `src/dalton/settings.py` | 渠道网关监听端口（默认 `8962`） | `channel-gateway`, `src/dalton/settings.py` | 网关启动一次；后端合成回退地址读取 | 重建 `channel-gateway` 容器或重启宿主机网关守护进程 | 否（默认 `8962`） |
| `GATEWAY_MODE` | `channel-gateway/src/config.ts` | `DALTON_GATEWAY_MODE` 的兼容启动模式别名（`incoming` 或 `outgoing`） | `integrations/dalton-channel-gateway` | 网关进程启动一次 | 重建 `channel-gateway` 容器或重启宿主机网关守护进程 | 否 |
| `DALTON_GATEWAY_MODE` | `channel-gateway/src/config.ts`, `launchd` | 渠道网关进程启动拓扑模式（`incoming` 入站双向带租约 / `outgoing` 仅出站通知） | `integrations/dalton-channel-gateway` | 网关进程启动一次 | 重建 `channel-gateway` 容器或重启宿主机网关守护进程 | 选填（默认 `incoming`） |
| `BACKEND_URL` | `channel-gateway/src/config.ts` | `DALTON_BACKEND_URL` 的兼容回连地址别名 | `integrations/dalton-channel-gateway` | 网关进程启动一次 | 重建 `channel-gateway` 容器或重启宿主机网关守护进程 | 否 |
| `DALTON_BACKEND_URL` | `channel-gateway/src/config.ts`, `docker-compose.core.yml`, `transcription_service/app.py` | 渠道网关与语音转写容器连接后端内部 API（应用编程接口）的基准地址（转写容器启动拉取也用它，须在拉取网页凭据前就绪） | `integrations/dalton-channel-gateway`, `src/dalton/transcription_service/app.py` | 网关或转写容器启动一次 | 重建 `channel-gateway` / `transcription` 容器或重启宿主机网关守护进程 | 按需（部署渠道网关或核心版转写容器时由编排或环境注入） |
| `DALTON_CHANNEL_GATEWAY_ENV_FILE` | `channel-gateway/src/config.ts` | 宿主机模式下渠道网关启动加载的本地环境文件路径 | `integrations/dalton-channel-gateway` | 网关进程启动一次 | 重启宿主机网关守护进程 | 否（仅宿主机守护进程模式使用） |
| `DALTON_FEISHU_CREDENTIAL_SOURCE` | `channel-gateway/src/config.ts`, `vault-credentials.ts` | 渠道网关启动获取渠道凭据与运行期开关的来源模式（`config.ts` 扩展为 `vault` / `env` / `deployment`；未设置时默认保持 `env` 以兼容存量单测与显式环境配置，宿主机 `com.dalton.channel-gateway.plist.template` 设为 `deployment` 启动拉取） | `integrations/dalton-channel-gateway` | 网关进程启动一次 | 重建 `channel-gateway` 容器或重启宿主机网关守护进程 | 否（渠道网关当前仅属 Everflow 形态，宿主机模板默认 `deployment`） |
| `LOCAL_INSTALL_GROUPS` | `setup_settings/catalog.py`, `local_runtime.py` | 上游本机沙箱（`local`）可选工具组逗号列表（由 `environment._plain_names()` 原生管理，Dalton 面板隐藏） | `src/server/services/setup_settings/`, `local_runtime.py` | 启动加载与 `setup_settings` 同步 | 上游逻辑原样保留 | 否（Dalton 默认使用 `docker` 沙箱） |
| `DALTON_ASR_JOBS_DIR` | `src/dalton/transcription_service/app.py`, `preflight.py` | 语音转写服务本地任务状态与 `.owner.lock` 锁文件目录 | `src/dalton/transcription_service/` | 转写进程启动一次 | 重建 `transcription` 容器 | 选填（编排内置默认路径） |
| `DALTON_ASR_USAGE_FILE` | `src/dalton/transcription_service/app.py`, `jobs.py` | 语音转写服务本地用量流水 JSONL（行分隔 JSON）文件路径覆盖 | `src/dalton/transcription_service/` | 转写进程启动 / 记录用量时 | 重建 `transcription` 容器 | 选填 |
| `DALTON_ASR_LOCK_TIMEOUT_S` | `src/dalton/transcription_service/app.py`, `owner_lock.py` | 语音转写服务启动获取单实例 `.owner.lock` 的超时秒数 | `src/dalton/transcription_service/` | 转写进程启动一次 | 重建 `transcription` 容器 | 选填 |
| `DALTON_ASR_WORKER_FACTORY` | `src/dalton/transcription_service/worker_registry.py` | `DALTON_ASR_WORKER_MODE=custom` 时动态加载的工作器工厂函数路径（`module:callable`） | `src/dalton/transcription_service/worker_registry.py` | 转写进程启动一次 | 重建 `transcription` 容器 | 否 |
| `DALTON_TRANSCRIPTION_DISABLED` | `src/dalton/transcription_service/app.py` | 显式以禁用空转模式启动语音转写进程（跳过锁获取与任务恢复） | `src/dalton/transcription_service/app.py` | 转写进程启动一次 | 重建 `transcription` 容器 | 否 |
| `DALTON_CHANNEL_SNAPSHOT_MAX_CONCURRENCY` | `src/dalton/channel_snapshot_storage.py` | 消息渠道图表层快照上传并发信号量上限 | `src/dalton/channel_snapshot_storage.py` | 首次初始化并发器时读取 | 重建 `backend` 容器 | 选填 |
| `DALTON_HEALTH_ON_STARTUP` | `src/server/app/setup.py` | 后端工作进程启动时是否异步执行数据源健康巡检预热（默认开启） | `src/server/app/setup.py` | 启动一次 | 重建 `backend` 容器 | 选填 |
| `DALTON_WORKSPACE_FILE_GC_DISABLED` | `src/server/services/workspace_file_gc.py` | 工作区文件垃圾回收后台任务紧急熔断开关（设为 `1` 时暂停启动） | `src/server/services/workspace_file_gc.py` | 启动一次 | 重建 `backend` 容器 | 选填（仅升级回滚维护使用） |
| `BURST_MAX_CONCURRENT` | `src/server/dependencies/usage_limits.py` | 单用户突发并发请求上限（默认 `10`） | `src/server/dependencies/usage_limits.py` | 启动导入一次 | 重建 `backend` 容器 | 选填 |
| `USER_SKILLS_CACHE_DIR` | `src/server/services/user_skills/materialize.py` | 用户自定义技能本地物化缓存目录覆盖 | `src/server/services/user_skills/materialize.py` | 物化技能时读取 | 重建 `backend` 容器 | 选填 |
| `SEC_FILINGS_CACHE_DIR` | `src/tools/sec/edgar.py` | 未启用对象存储时 `edgar_engine` 本地文件缓存目录覆盖 | `src/tools/sec/edgar.py` | 启动初始化存储时 | 重建 `backend` 容器 | 选填 |
| `DALTON_SEC_CACHE_DIR` | `plugins/dalton_sec/dalton_sec_mcp_server.py` | `dalton_sec` 内置 MCP（模型上下文协议）服务本地文件缓存目录覆盖 | `plugins/dalton_sec/dalton_sec_mcp_server.py` | MCP 子进程启动时 | 重建 `backend` 与工作区沙箱容器 | 选填 |
| `EDGAR_VERIFY_SSL` | `src/tools/market_data/sec_filings.py` | 直接请求 SEC 接口时是否校验证书（企业自签代理排障用，默认 `true`） | `src/tools/market_data/sec_filings.py` | 每次请求读取 | 重建 `backend` 容器 | 否 |
| `TICKERTICK_BASE_URL` | `src/data_client/tickertick/client.py` | TickerTick 公开金融新闻源接口根地址覆盖 | `src/data_client/tickertick/client.py` | 启动导入一次 | 重建 `backend` 容器 | 选填 |
| `RESULT_LOG_ENABLED` | `src/llms/result_logger.py` | 是否将模型调用结果摘要写入本地调试日志（默认 `true`） | `src/llms/result_logger.py` | 构造日志器时读取 | 重建 `backend` 容器 | 选填 |
| `RESULT_LOG_DIR` | `src/llms/result_logger.py` | 模型调用结果本地调试日志目录路径 | `src/llms/result_logger.py` | 构造日志器时读取 | 重建 `backend` 容器 | 选填 |
| `LANGALPHA_WEB_DIST` | `src/server/app/web_dist.py` | 单体/桌面模式下由 FastAPI（Python 异步网页框架）直接托管的前端构建产物目录 | `src/server/app/web_dist.py` | 启动挂载路由时读取 | 重启本机或桌面后端进程 | 否（核心版由 Caddy 托管前端） |
| `ANTHROPIC_BASE_URL` | `src/llms/endpoints.py:29` | Anthropic SDK（软件开发工具包）全局基础端点覆盖（生产与核心安装无网页编辑需求，保留在 `.env`） | `src/llms/endpoints.py`, `langchain-anthropic` | 每次构造客户端时动态读取 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `ANTHROPIC_API_URL` | `src/llms/endpoints.py:29` | `langchain-anthropic` 高优先级端点覆盖兼容别名（保留在 `.env`） | `src/llms/endpoints.py`, `langchain-anthropic` | 每次构造客户端时动态读取 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `OPENAI_BASE_URL` | `src/llms/endpoints.py:30`, `embeddings/config.py:145` | OpenAI 官方 SDK 与默认向量嵌入全局基础端点覆盖（保留在 `.env`；向量嵌入探测复用 `resolve_embedding_base_url()` 保持一致） | `src/llms/endpoints.py`, `embeddings/config.py` | 每次构造客户端时动态读取 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `OPENAI_API_BASE` | `src/llms/endpoints.py:30` | `langchain-openai` 高优先级端点覆盖兼容别名（保留在 `.env`；向量嵌入请求不读取本变量） | `src/llms/endpoints.py` | 每次构造客户端时动态读取 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `DALTON_EMBEDDING_BASE_URL` | `src/dalton/embeddings/config.py` | 自定义向量嵌入接口根地址（不开放网页编辑、保留在 `.env`，保存校验与探测均只读环境并经 `egress_policy.py` 出站校验） | `src/dalton/embeddings/config.py` | 每次生成嵌入请求时读取 | 修改 `.env` 后重建 `backend` 容器 | 选填 |
| `DALTON_WHISPER_API_BASE_URL` | `.env.core.example`, `whisper_worker.py:72` | Whisper 兼容语音识别接口根地址（不开放网页编辑、保留在 `.env`，自定义非官方地址须配专用密钥或开启免鉴权并经出站校验） | `src/dalton/transcription_service/whisper_worker.py` | `transcription` 容器启动读取 | 修改 `.env` 后重建 `transcription` 与 `backend` 容器 | 选填 |

---

### 1.3 B 类：第三方集成凭据与业务开关（收敛至管理员网页填写，共 116 项）

> **治理准则**：B 类变量为外部平台颁发的应用凭据（Client ID〔客户端标识〕、Client Secret〔客户端密钥〕、API Key〔接口访问密钥〕、Bot Token〔机器人令牌〕）、合规请求头或可选功能开关。管理员在可验证登录会话下通过 **「设置 → 团队管理 → 集成凭据」** 填写后按行加密存入 `deployment_settings` 表，同一组凭据按修订号成组原子读写，布尔开关显式保存 `"true"` / `"false"`（点击「恢复默认」删行），通过 Redis 广播与 60 秒轮询同步到各后端工作进程；若运维人员已在真实环境变量或 `.env` 中显式赋非空值，则以启动环境快照为准并在网页上只读锁定展示。

#### B1. Google OAuth 客户端、飞书开放平台应用与事件验签凭据及个人连接器能力开关（第 1 批上线，10 项）

> **能力开关与交付批次引用说明**：个人连接器的能力开关变量名（`DALTON_CAP_*`）、各部署形态默认值及具体连接器交付批次统一由个人连接设计（`docs/dalton/features/google-workspace-official.md`）定义；需在「集成凭据」页面展示的个人连接器能力开关直接导入个人连接设计导出的能力常量注册进表单白名单，并复用本文的三态布尔存储机制（开启写 `"true"`、关闭写 `"false"`、恢复默认执行 `DELETE` 删行）。

| 变量名 | 来源 | 用途 | 谁读取 | 读取时机 | 改动后生效方式 | 核心安装是否需要 |
|---|---|---|---|---|---|---|
| `DALTON_GOOGLE_OAUTH_CLIENT_ID` | 生产 `.env`、`src/dalton/deployment_credentials/catalog.py` | Google Cloud OAuth 2.0 Web 应用客户端标识，作为个人 Google 连接器的部署级客户端凭据 | 部署凭据就绪判定 `google_oauth_ready()` 及个人连接设计（`docs/dalton/features/google-workspace-official.md`）定义的 Google 授权服务 | 每次调用 `get_credential_group("google_oauth")` 按唯一来源（启动环境 `_at_start` > 数据库同一 `revision` 快照）成组读取 | 网页成对保存后经 Redis 广播**立即热生效** | 按需（满足 Google 回调域名条件且启用 Google 个人连接器时填写） |
| `DALTON_GOOGLE_OAUTH_CLIENT_SECRET` | 生产 `.env`、`src/dalton/deployment_credentials/catalog.py` | Google Cloud OAuth 2.0 Web 应用客户端密钥（密文存储，零字符回显） | 同上，供 `google_oauth_ready()`、客户端连通性探测与个人连接模块读取 | 同上，经同一 `get_credential_group("google_oauth")` 整组取值 | 网页成对保存后经 Redis 广播**立即热生效** | 按需（满足 Google 回调域名条件且启用 Google 个人连接器时填写） |
| `DALTON_FEISHU_APP_ID` | `channel-gateway`, `src/dalton/` | 飞书开放平台企业自建应用 App ID（同时支撑个人飞书连接器与飞书机器人渠道） | 部署凭据就绪判定 `feishu_app_ready()`、个人连接模块、内部兼容端点 `POST .../feishu-credentials`、新运行期拉取端点 `POST .../runtime-credentials`、`dalton-channel-gateway` | 第 3 批经迁移 `d068` 将主管理员 Vault 凭据幂等迁入 `deployment_settings` 并收口 `report_delivery.py` 后，统一经 `get_credential_group("feishu_app")` / `resolve_credential_group("feishu_app")` 按 **`env > saved > unset`** 取值 | 网页保存后后端与个人连接器经 Redis 广播**立即热生效**；Everflow 渠道网关采用启动拉取生效，网页保存后展示 `gateway_hint` 提示管理员重启网关（修改既有 `App ID` 时前端额外提醒重启网关并通知成员重新绑定飞书账号） | 按需（启用飞书个人连接器时网页填写） |
| `DALTON_FEISHU_APP_SECRET` | `channel-gateway`, `src/dalton/` | 飞书开放平台企业自建应用 App Secret（密文存储，零字符回显；从沙箱环境与沙箱 Vault 文件双路径剔除并在线清理存量沙箱） | 同上 | 同上 | 同上 | 按需（启用飞书个人连接器时网页填写） |
| `DALTON_FEISHU_ENCRYPT_KEY` | `[新增·第1批]` `src/dalton/deployment_credentials/catalog.py` | 飞书开放平台事件订阅加密与验签密钥（Encrypt Key，归属 `"feishu_event"` 组，密文存储、零字符回显，从沙箱双路径剔除并在线清理） | 个人连接设计定义的飞书事件回调验签与解密模块（统一经 `get_credential_group("feishu_event")` 读取） | 每次处理飞书事件回调时经 `get_credential_group("feishu_event")` 按唯一来源（启动环境 `_at_start` > 数据库同一 `revision` 快照 > 未配置空映射）整组择源读取，与 `"feishu_app"` 组各自择源 | 网页保存后经 Redis 广播（漏通知 60 秒轮询收敛）**立即热生效**（可在网页独立填写与轮换） | 按需（启用飞书事件订阅加密验签时网页填写） |
| `DALTON_FEISHU_VERIFICATION_TOKEN` | `[新增·第1批]` `src/dalton/deployment_credentials/catalog.py` | 飞书开放平台事件订阅验证令牌（Verification Token，归属 `"feishu_event"` 组，密文存储、零字符回显，从沙箱双路径剔除并在线清理） | 个人连接设计定义的飞书事件回调令牌核验模块（统一经 `get_credential_group("feishu_event")` 读取） | 同上，经 `get_credential_group("feishu_event")` 按 `env > saved > unset` 从同一 `revision` 快照整组择源读取，与 `"feishu_app"` 组各自择源 | 网页保存后经 Redis 广播**立即热生效**（可在网页独立填写与轮换） | 按需（启用飞书事件订阅回调核验时网页填写） |
| `DALTON_CAP_GOOGLE_CALENDAR` | `src/dalton/capabilities.py`, `src/dalton/integrations/constants.py` | **[网页开放]** Google 个人日历连接能力三态开关（Everflow 默认 `true`、核心版默认 `false`；不满足 Google 回调域名条件时网页置灰提示） | `src/dalton/capabilities.py` | 每次能力求值与每轮构建智能体时读取 | 网页保存后经 Redis 广播**立即热生效**（智能体工具于下一轮对话生效） | 按需（核心版默认关闭，管理员可开启） |
| `DALTON_CAP_GOOGLE_GMAIL` | `src/dalton/capabilities.py`, `src/dalton/integrations/constants.py` | **[网页开放]** Gmail 个人邮箱连接能力三态开关（Everflow 默认 `true`、核心版默认 `false`；不满足 Google 回调域名条件时网页置灰提示） | `src/dalton/capabilities.py` | 每次能力求值与每轮构建智能体时读取 | 网页保存后经 Redis 广播**立即热生效**（智能体工具于下一轮对话生效） | 按需（核心版默认关闭，管理员可开启） |
| `DALTON_CAP_FEISHU_CALENDAR` | `src/dalton/capabilities.py`, `src/dalton/integrations/constants.py` | **[网页开放]** 飞书个人日历连接能力三态开关（Everflow 默认 `true`、核心版默认 `false`） | `src/dalton/capabilities.py` | 每次能力求值与每轮构建智能体时读取 | 网页保存后经 Redis 广播**立即热生效**（智能体工具于下一轮对话生效） | 按需（核心版默认关闭，管理员可开启） |
| `DALTON_CAP_FEISHU_MAIL` | `src/dalton/capabilities.py`, `src/dalton/integrations/constants.py` | **[网页开放]** 飞书个人邮箱连接能力三态开关（Everflow 默认 `true`、核心版默认 `false`） | `src/dalton/capabilities.py` | 每次能力求值与每轮构建智能体时读取 | 网页保存后经 Redis 广播**立即热生效**（智能体工具于下一轮对话生效） | 按需（核心版默认关闭，管理员可开启） |

#### B2. 公开金融市场数据源与 SEC 合规身份（第 2 批定稿，7 项：网页开放 2 项、兼容别名合并 2 项、留归环境/个人密钥库 2 项、上游新增可选项 1 项）

| 变量名 | 来源 | 用途与第 2 批定稿处置 | 谁读取 | 读取时机 | 改动后生效方式 | 核心安装是否需要 |
|---|---|---|---|---|---|---|
| `SEC_USER_AGENT` | `.env.core.example`, `src/dalton/sec_identity.py`, `plugins/dalton_sec/mcp.json` | **[网页开放 · 主字段]** 访问美国证监会 EDGAR（Electronic Data Gathering, Analysis, and Retrieval，电子数据收集分析与检索系统）必填的 `User-Agent`（客户端身份标识请求头，格式 `机构名 联系邮箱`，默认占位符保持 `DaltonResearch sec-contact@example.com`） | `src/dalton/sec_identity.py`, `src/tools/sec/edgar.py`, `src/dalton/autonomy/probes/sec.py`, `src/dalton/data_jobs/task_config.py`, `src/server/app/sec_proxy.py`, `plugins/dalton_sec/dalton_sec_mcp_server.py` 及沙箱内 SEC 技能脚本 | 后端与数据任务容器转发统一基于启动快照与已提交快照调用 `resolve_sec_user_agent()`（优先级 `SEC_USER_AGENT > EDGAR_IDENTITY > DALTON_SEC_USER_AGENT > DALTON_DATA_TASK_SEC_USER_AGENT > 默认值`），在展开 MCP 配置前同步派生值；`plugins/dalton_sec/mcp.json` 同时声明 `SEC_USER_AGENT` 与 `EDGAR_IDENTITY` 传入沙箱 | **当前工作进程立即生效**，其余进程经 Redis 通知（60 秒轮询兜底）收敛；**新建或重新创建的工作区电脑**（及下一次重连的本机与受信任 SSH 电脑）使用新值，页面附「管理计算机」入口（见 §2.4 ①③） | 强烈推荐（启用美股财报检索时网页填写） |
| `EDGAR_IDENTITY` | `.env.example`, `src/dalton/sec_identity.py`, `src/tools/sec/edgar.py`, `plugins/dalton_sec/mcp.json` | **[兼容别名 · 合并至 `SEC_USER_AGENT`]** 上游与沙箱 `edgartools` 兼容身份别名；启动环境显式设置时锁定网页 `SEC_USER_AGENT` 只读并展示来源名，运行期在重建 MCP 配置前由 `sync_sec_identity_env()` 同步派生同值，并经 `plugins/dalton_sec/mcp.json` 传给新建、重建或重连的工作区电脑 | `src/dalton/sec_identity.py`, `src/tools/sec/edgar.py`, `src/dalton/data_jobs/task_config.py`, 沙箱内 `edgartools` 与技能脚本 | 随 `resolve_sec_user_agent()` 统一解析并同步至后端、数据任务及新建/重新创建（或本机与受信任 SSH 重连）的工作区电脑 | 随 `SEC_USER_AGENT` 同步生效；`.env` 显式赋值时整组只读锁定 | 否（网页统一填 `SEC_USER_AGENT`） |
| `EDGAR_SANDBOX_IDENTITY` | `.env.example`, `src/ptc_agent/core/sandbox/ptc_sandbox.py` | **[上游 #930 · 可选]** 工作区电脑里 EDGAR 请求使用的身份（与后端自己的身份分开）；未设置时沙箱沿用 `EDGAR_IDENTITY` | `src/ptc_agent/core/sandbox/ptc_sandbox.py`（`_sandbox_edgar_identity()`） | 创建或重新创建工作区电脑时注入为沙箱的 `EDGAR_IDENTITY` | 新建或重新创建的工作区电脑生效 | 否（Everflow 生产未设置） |
| `DALTON_SEC_USER_AGENT` | `src/dalton/autonomy/probes/sec.py`, `src/dalton/sec_identity.py`, `src/dalton/data_jobs/task_config.py` | **[兼容别名 · 合并至 `SEC_USER_AGENT`]** Dalton 探测与数据任务历史兼容别名（连同 `DALTON_DATA_TASK_SEC_USER_AGENT` 纳入锁定检测与 `collect_container_data_task_env()` 同源覆盖；优先级位于 `SEC_USER_AGENT` 与 `EDGAR_IDENTITY` 之后以保持通用配置兼容） | `src/dalton/sec_identity.py`, `src/dalton/autonomy/probes/sec.py`, `src/dalton/data_jobs/task_config.py` | 每次调用 `resolve_sec_user_agent()` 与组装数据任务容器环境时 | 保留 `.env` 兼容回退与只读锁定，数据任务容器转发统一写入 `resolve_sec_user_agent()` 结果，网页统一经 `SEC_USER_AGENT` 维护 | 否（网页统一填 `SEC_USER_AGENT`） |
| `FMP_API_KEY` | `.env.core.example`, `.env.example`, `setup_settings/catalog.py` | **[网页开放]** Financial Modeling Prep 公开股票行情、财务报表、估值与宏观接口密钥（后端客户端内存缓存、行情路由 `quota_marker_reset()` 与 `429` 每日配额标记统一按密钥指纹隔离；保持在脱敏与按值过滤集合之外，沙箱内可见性与按值过滤行为与今天 `.env` 配置保持一致） | 后端 `src/data_client/{fmp,market_data_provider,registry}`、`calendar.py`、`market_data.py`、`earnings_call.py`、`coverage/service.py`、`watchlist/consensus.py`；沙箱 `plugins/langalpha_market_data/{price_data,fundamentals,macro}` 及 `FMPClient` | 后端按当前修订快照调用 `resolve_fmp_api_key()` / `get_fmp_client()`（清钥与换钥时刷新客户端并切换对应密钥指纹的缓存与配额桶）；沙箱沿用现状在新建或重新创建电脑（及本机与受信任 SSH 重连）时由 `mcp.json` 注入 | **后端当前进程立即生效**，其余进程经 Redis 通知（60 秒轮询兜底）收敛；**新建或重新创建的工作区电脑使用新密钥**（存量托管沙箱继续持有旧值属已知现状，页面附「管理计算机」操作入口，见 §2.4 ③） | 推荐（具备 `yfinance` 回退的股票/财报工具在缺省时自动回退免密钥 `yfinance`，FMP 专属宏观/大宗/外汇工具返回结构化待配置状态） |
| `ALPHA_VANTAGE_API_KEY` | `.env.example`, `scripts/dalton/bridge_subprocess_env.py` | **[剔除网页编辑 · 留归 `.env`]** Alpha Vantage 历史预留密钥（当前 `src/` 与 `plugins/` 仅保留桥接名录，自定义插件密钥归口个人密钥库，详见 §5.2.2） | 自定义第三方插件（经个人 Vault 读取） | — | 自定义插件在「插件 → 密钥」维护 | 否 |
| `X_BEARER_TOKEN` | `.env.example`, `plugins/alternative_data/` | **[剔除网页编辑 · 归口个人密钥库]** X（原 Twitter）官方只读令牌（`plugins/alternative_data/mcp.json` 默认 `env: {}` 主路径读取个人 Vault，内置 `x_mcp_server.py` 保留宿主机 `.env` 显式配置回退，Everflow 对话走 `xai-oauth`，详见 §5.2.2） | `plugins/alternative_data/x_mcp_server.py`（主路径 `vault.get("X_BEARER_TOKEN")`，兼容 `os.getenv("X_BEARER_TOKEN")` 回退） | 沙箱内调用 `vault.get()` 时读取 | 用户在「插件 → 密钥」保存后立即同步沙箱（单租户运维亦可在 `.env` 配置） | 否（按需在「插件 → 密钥」添加） |

#### B3. 网页搜索与网页抓取服务商密钥及端点（第 2 批定稿，8 项：网页开放 6 项［含动态密钥池］、留归环境 2 项）

| 变量名 | 来源 | 用途与第 2 批定稿处置 | 谁读取 | 读取时机 | 改动后生效方式 | 核心安装是否需要 |
|---|---|---|---|---|---|---|
| `TAVILY_API_KEY` | `.env.core.example`, `.env.example`, `web_providers.json`, `catalog.py` | **[网页开放]** Tavily 面向智能体优化的网页搜索接口密钥（独立核心版默认主搜索路由 `search_api: tavily`；Everflow 默认 `serper`，配置后供成员在个人偏好选用） | `src/tools/web/providers/tavily.py`, `src/dalton/web_search_spec.py` | 后端每次执行搜索与每轮对话组装工具时动态读取 | 网页保存后**下一轮对话生效**（核心版默认启用，Everflow 作为成员可选服务商就绪） | 推荐（核心版默认主搜索服务商） |
| `SERPER_API_KEY` | `.env.core.example`, `.env.example`, `web_providers.json`, `catalog.py` | **[网页开放]** Serper（Google 搜索结果接口）服务密钥（Everflow 默认主搜索路由 `search_api: serper`；核心版配置后供成员切换选用，核心版仅配本项时亦可挂载 `WebSearch`） | `src/tools/web/providers/serper.py`, `src/dalton/web_search/serper_dated.py` | 后端每次执行搜索与每轮组装工具时动态读取 | 网页保存后**下一轮对话生效** | 选填（与 Tavily 等多选一或并存） |
| `EXA_API_KEY` | `.env.core.example`, `.env.example`, `web_providers.json` | **[网页开放]** Exa 语义网页搜索引擎接口密钥（配置后作为可选搜索服务商就绪） | `src/tools/web/providers/exa.py` | 后端每次执行搜索与每轮组装工具时动态读取 | 网页保存后**下一轮对话生效** | 选填 |
| `BOCHA_API_KEY` | `src/tools/manifest/web_providers.json`, `bocha.py` | **[网页开放]** 博查（Bocha）中文互联网搜索接口密钥（配置后作为可选搜索服务商就绪） | `src/tools/web/providers/bocha.py` | 后端每次执行搜索与每轮组装工具时动态读取 | 网页保存后**下一轮对话生效** | 选填（中文投研场景推荐） |
| `FIRECRAWL_API_KEY` | `.env.core.example`, `.env.example`, `web_providers.json`, `firecrawl.py` | **[网页开放 · 含动态池 `FIRECRAWL_API_KEY_2…N`]** Firecrawl 网页抓取与站点爬取密钥池（环境池统一按去空白非空值判定整池锁定，空占位值视同未设置；网页写入由 `key_pools` 独占且上限 16 槽，旧环境 `source="env"` 原样保留超过 16 槽的全部连续槽位供运行与展示探测；已存槽位探测校验 `expected_revision`；核心版 `agent_config.core.yaml` 对齐 `fetch_chain: ["inhouse", "firecrawl"]`，详见 §2.3） | `src/tools/web/providers/firecrawl.py`、`resolve_firecrawl_key_pool()`（纯后端执行） | 每次实例化 `FirecrawlAPI`、渲染管理页与按修订号执行逐槽探测时共用整池快照 | 当前进程**立即生效**，其余进程经 Redis 通知收敛（双形态均作为 `inhouse` 抓取受阻时的自动回退，冷却故障自动切换备用槽位） | 选填（默认优先走免密钥内置抓取器） |
| `FIRECRAWL_BASE_URL` | `src/tools/web/providers/firecrawl.py`, `setup_settings/key_test.py` | **[剔除网页编辑 · 留归 `.env`]** 自托管 Firecrawl 服务端点根地址（默认 `https://api.firecrawl.dev`；决定已保存或 `.env` 锁定的 Firecrawl 密钥外发去向，核心安装使用官方云无需修改，自建实例固定在 `.env`，详见 §5.2.2） | `src/tools/web/providers/firecrawl.py`, `key_test.py` | 启动环境读取 | 修改 `.env` 后重建 `backend` 容器 | 否（仅自建私有 Firecrawl 服务时在 `.env` 配置） |
| `PARALLEL_API_KEY` | `.env.core.example`, `.env.example`, `web_providers.json` | **[网页开放]** Parallel 网页深度检索与抓取服务密钥（配置后作为可选搜索服务商就绪） | `src/tools/web/` | 后端每次调用与每轮组装工具时动态读取 | 网页保存后**下一轮对话生效** | 选填 |
| `SEARCH_PROVIDER_MIN_TIER` | `src/config/env.py`, `src/tools/web/manifest.py` | **[剔除网页编辑 · 留归 `.env`]** 上游 `HOST_MODE=platform` 计费套餐搜索档位门槛（Everflow 与核心安装均运行于 `HOST_MODE=oss` 免套餐门禁模式，详见 §5.2.2） | `src/config/env.py`, `src/tools/web/manifest.py` | 仅 `HOST_MODE=platform` 生效 | 留归 `.env` | 否 |

#### B4. 部署级通用显示、团队策略、异常监控与可选外部扩展（第 2 批定稿，35 项：网页开放 18 项、明确留归 `.env` 17 项）

| 变量名 | 来源 | 用途与第 2 批定稿处置 | 谁读取 | 读取时机 | 改动后生效方式 | 核心安装是否需要 |
|---|---|---|---|---|---|---|
| `BRAND_NAME` | `.env.core.example`, `src/dalton/settings.py` | **[网页开放]** 自定义系统显示品牌名称（默认核心安装 `Dalton`、Everflow `Everflow`；新装 `init.sh` 省去默认写入 `BRAND_NAME` 与 `VITE_BRAND_NAME`，升级仅自动释放带安装器标记的默认项） | `src/dalton/settings.py:get_brand_name`, `/api/v1/dalton/capabilities`, `/api/v1/dalton/public-config` | 后端每次请求动态读取；SPA（Single-Page Application，单页前端应用）主界面标题、登录页、侧栏字标与 i18n（Internationalization，多语言国际化）`{brand}` 在第 4 批经 `public-config` 与 `useCapabilities()` 运行期切换 | 后端能力接口 `brandName`、服务端分享载荷与第 4 批接入后的 SPA 主界面**保存即生效**（预编译静态 `/help` 站点保持构建期中性标题，运行期替换留待 §9 排期） | 选填（默认 `Dalton`） |
| `DALTON_TIMEZONE` | `.env.core.example`, `src/dalton/settings.py` | **[网页开放]** 部署默认业务、每日预算与自治日切时区（IANA〔Internet Assigned Numbers Authority，互联网号码分配局〕时区名，默认核心安装 `UTC`、Everflow `Asia/Shanghai`；升级仅自动释放带安装器标记的默认项，运维也可显式执行 `--unlock-web-settings`） | `src/dalton/settings.py:get_dalton_config`, `src/dalton/budget/service.py` | `get_dalton_config()` 缓存刷新后按轮次、自治与默认时区预算日切读取 | 网页保存后**下一轮对话生效**（自治巡检及采用部署默认时区的预算日切立即按新时区计算；已单独保存预算配置时区的账户优先沿用已存时区） | 选填 |
| `DALTON_INVITE_EMAIL_DOMAIN` | `.env.core.example`, `src/dalton/settings.py` | **[网页开放]** 本地账号与受邀成员默认补全的内部邮箱域名后缀（默认 `team.dalton.local`；`upgrade.sh` 原样保留存量 `.env` 中已配置的邀请域名以维持既有账号登录解析稳定） | `src/dalton/settings.py`, `src/dalton/invites.py` | 每次登录规范化与生成邀请时读取 | 当前进程**立即生效**，其余进程经 Redis 通知收敛 | 选填（默认 `team.dalton.local`） |
| `DALTON_OPERATOR_LLM_ENDPOINTS` | `.env.core.example`, `src/dalton/settings.py`, `egress_policy.py` | **[剔除网页编辑 · 留归 `.env`]** 部署者授信的内网推理端点私网豁免白名单（守护 `core_internal` 内网隔离边界，团队共享私有网关统一走「模型与供应商」页，详见 §5.2.2） | `src/dalton/settings.py`, `src/dalton/llm/egress_policy.py` | 每次校验自定义模型出站地址时读取 | 修改 `.env` 后重建 `backend` 容器 | 选填（仅部署者在 `.env` 声明） |
| `DALTON_DISABLED_PROVIDERS` | `src/dalton/settings.py` | **[网页开放]** 部署级全局熔断禁用的模型供应商标识列表（逗号分隔） | `src/dalton/settings.py:get_disabled_providers` | 每次组装可用模型列表与发起模型调用时读取 | 当前进程**立即生效**，其余进程经 Redis 通知收敛 | 选填 |
| `DALTON_ASSIST_FALLBACK_MODEL` | `src/dalton/settings.py`, `src/dalton/llm/assist.py` | **[网页开放]** 轻量结构化辅助任务的部署级兜底模型标识列表（逗号分隔，保存时限定系统非 `contributor` 变体） | `src/dalton/settings.py:get_assist_fallback_models`, `assist.py` | 每次辅助任务模型路由时读取 | 当前进程**立即生效**，其余进程经 Redis 通知收敛 | 选填 |
| `DALTON_BUDGET_GATE` | `src/dalton/settings.py`, `src/dalton/budget/gate.py` | **[网页开放]** 团队每日美元费用上限硬门禁开关（`boolean_one` 控件：开启写 `"1"`，关闭或恢复默认删行） | `src/dalton/settings.py`, `src/dalton/budget/gate.py` | 每次回合准入检查时动态读取 | 当前进程**立即生效**，其余进程经 Redis 通知收敛 | 选填（开启每日费用强控时打开） |
| `DALTON_COMPUTER_CLI_TOKENS_ENABLED` | `src/dalton/settings.py`, `src/dalton/dalton.yaml` | **[剔除网页编辑 · 留归 `.env`]** 沙箱内 `la` 命令行 `lac1.*` 令牌开关（架构定案保持关闭以隔离跨人派活同机身份，且关停需配套执行宿主机吊销脚本，详见 §5.2.2） | `src/dalton/settings.py` | 签发/核验 CLI 令牌时读取 | 保持关闭，仅运维 `.env` 控制 | 否 |
| `DALTON_ARTIFACT_PUBLISHING_ENABLED` | `src/dalton/settings.py` | **[网页开放]** 产物发布、版本与划词评论总开关（三态布尔：核心安装默认 `true`、Everflow 代码默认 `false`） | `src/dalton/settings.py`, `/api/v1/dalton/capabilities` | 接口权限每次读取，主智能体 `reply_to_comment` 工具按轮次注册 | 接口与界面刷新经 Redis 通知收敛，智能体工具**下一轮对话生效** | 选填（核心默认开启） |
| `DALTON_CAP_COLLEAGUE_SHARING` | `src/dalton/capabilities.py` | **[网页开放]** 同事工作区共享与智能体跨区访问能力开关（三态布尔：Everflow 默认 `true`、核心安装默认 `false`） | `src/dalton/capabilities.py` | 每次能力求值与每轮构建智能体时读取 | 共享权限刷新经 Redis 通知收敛，跨区工具与 `<activity>` **下一轮对话生效** | 选填 |
| `DALTON_COLLEAGUE_DISPATCH_ENABLED` | `src/dalton/settings.py`, `src/tools/secretary/` | **[网页开放]** 研究总监向同事可写（`rw`）工作区直接派活开关（三态布尔，默认 `false`；服务端写入与运行期执行双端统一核验 `has_capability(CapabilityId.COLLEAGUE_SHARING)`） | `src/dalton/settings.py:is_colleague_dispatch_enabled`, `src/tools/secretary/` | 保存写入与派活鉴权每次核验 `COLLEAGUE_SHARING`，研究总监提示词按轮次构建 | 派活鉴权刷新经 Redis 通知收敛，角色提示**下一轮对话生效** | 选填 |
| `SANDBOX_PROVIDER` | `.env.core.example`, `.env.example`, `catalog.py` | **[网页开放]** 新建工作区电脑默认沙箱提供商（`docker` / `daytona` / `e2b`；切换将改变后续新建计算机的代码执行位置与工作区文件驻留边界；移除 `docker-compose.core.yml:210` 与新装 `init.sh` 默认注入） | `src/ptc_agent/config/utils.py`, `apply.py` | 启动加载 + `apply.py:_rebuild_config()` 刷新 | **新建沙箱生效**（后续新建计算机在所选本地 Docker 或云端 Daytona / E2B 平台运行，存量计算机保持原提供商底座，页面常驻说明） | 选填（默认 `docker`） |
| `DAYTONA_API_KEY` | `.env.example`, `setup_settings/catalog.py` | **[网页开放]** Daytona 云端沙箱平台 API 密钥（当合并配置下 `daytona` 处于可创建范围——含生效默认提供商或 YAML `sandbox.offered_providers` 已开放提供商，零存量实例同样适用——时要求保持非空密钥；存在存量实例时更换或清除密钥需确认跨账号重连影响；与沙箱环境隔离） | `src/ptc_agent/core/sandbox/providers/daytona.py` | `_rebuild_config()` 刷新提供商缓存后，新建或重连 Daytona 沙箱时读取 | **新建沙箱**（及同云账号下 Daytona 沙箱后续唤醒重连）生效 | 否（仅用 Daytona 云沙箱时填） |
| `DAYTONA_SECRET_NAMESPACE` | `.env.example`, `core.py`, `apply.py` | **[剔除网页编辑 · 留归 `.env`]** Daytona 云端平台机密目录命名空间（由部署运维管理；自托管或平台模式在配置 `sandbox.platform_secrets` 时均按命名空间隔离并固定云端 Secret 句柄，详见 §5.2.2） | `src/ptc_agent/core/sandbox/providers/daytona.py`, `apply.py` | 平台机密生成与对账时读取 | 留归 `.env` 由部署运维管理 | 否 |
| `E2B_API_KEY` | `.env.example`, `setup_settings/catalog.py` | **[网页开放]** E2B 云端安全沙箱平台 API 密钥（当合并配置下 `e2b` 处于可创建范围——含生效默认提供商或 YAML `sandbox.offered_providers` 已开放提供商，零存量实例同样适用——时要求保持非空密钥；存在存量实例时更换或清除密钥需确认跨账号重连影响；与沙箱环境隔离） | `src/ptc_agent/core/sandbox/providers/e2b.py` | `_rebuild_config()` 刷新提供商缓存后，新建或重连 E2B 沙箱时读取 | **新建沙箱**（及同云账号下 E2B 沙箱后续唤醒重连）生效 | 否（仅用 E2B 云沙箱时填） |
| `E2B_SECRET_NAMESPACE` | `.env.example`, `core.py`, `apply.py` | **[剔除网页编辑 · 留归 `.env`]** E2B 云端平台机密目录命名空间（由部署运维管理，理由同 `DAYTONA_SECRET_NAMESPACE`，详见 §5.2.2） | `src/ptc_agent/core/sandbox/providers/e2b.py`, `apply.py` | 平台机密生成与对账时读取 | 留归 `.env` 由部署运维管理 | 否 |
| `E2B_DOMAIN` | `.env.example`, `core.py` | **[剔除网页编辑 · 留归 `.env`]** 自建私有 E2B 集群根域名（属底层网络拓扑且后端携带 `E2B_API_KEY` 直连，固定在 `.env`，详见 §5.2.2） | `src/ptc_agent/core/sandbox/providers/e2b.py` | 创建沙箱时读取 | 留归 `.env` | 否 |
| `E2B_API_URL` | `.env.example`, `core.py` | **[剔除网页编辑 · 留归 `.env`]** 自建私有 E2B 控制面接口地址（同上属基础设施网络边界，详见 §5.2.2） | `src/ptc_agent/core/sandbox/providers/e2b.py` | 创建沙箱时读取 | 留归 `.env` | 否 |
| `E2B_SANDBOX_URL` | `.env.example`, `core.py` | **[剔除网页编辑 · 留归 `.env`]** 自建私有 E2B 沙箱数据面地址（同上属基础设施网络边界，详见 §5.2.2） | `src/ptc_agent/core/sandbox/providers/e2b.py` | 创建沙箱时读取 | 留归 `.env` | 否 |
| `PLUGIN_MARKETPLACE_URL` | `.env.example`, `src/config/env.py` | **[网页开放]** 外部插件市场（Discover 页签）目录索引仓库或公开归档地址（网页仅接受纯净 `https://` 地址，要求用户凭据段、查询参数与片段标识均为空，日志仅记录主机名；存在已存令牌时改地址须同步重填令牌并二次确认；探测、目录校验与实际下载全程传递同一配置 `revision` 快照） | `src/config/env.py`, `src/server/services/plugins/{marketplace,fetch,source}.py` | 入口处一次性读取 `MarketplaceCredentialSnapshot(revision, url, token)` 并贯穿目录缓存（`r{revision}:{url}`）、`lists_source` 与归档下载 | 当前进程**立即生效**，其余进程经 Redis 通知（60 秒轮询兜底）收敛 | 选填 |
| `PLUGIN_MARKETPLACE_TOKEN` | `.env.example`, `src/config/env.py` | **[网页开放]** 访问私有 GitHub 插件市场目录仓库的只读令牌（与同修订号 `PLUGIN_MARKETPLACE_URL` 成对绑定传递，逐跳执行 `pin_public_url` 校验且仅首跳向该仓库对应的 `api.github.com` 路径发送令牌，与沙箱隔离） | `src/config/env.py`, `src/server/services/plugins/{marketplace,fetch,source}.py` | 同上，随同一 `MarketplaceCredentialSnapshot` 快照读取 | 当前进程**立即生效**，其余进程经 Redis 通知（60 秒轮询兜底）收敛 | 选填 |
| `AUTOMATION_WEBHOOK_URL` | `.env.example`, `src/config/env.py` | **[剔除网页编辑 · 留归 `.env`]** 定时自动化任务执行完成后的全局外部 Webhook（网络事件回调钩子）接收地址（决定全实例自动化结果外发目的地且路径常含内嵌令牌，留归服务器 `.env`，详见 §5.2.2） | `src/config/env.py`, `src/server/services/webhook_client.py` | 启动导入一次 | 修改 `.env` 后重建 `backend` 容器 | 否（核心安装默认使用站内与渠道通知） |
| `AUTOMATION_WEBHOOK_SECRET` | `.env.example`, `src/config/env.py` | **[剔除网页编辑 · 留归 `.env`]** 自动化全局外部 Webhook 请求体 HMAC（基于哈希的消息认证码）签名密钥（与 `AUTOMATION_WEBHOOK_URL` 成对留归 `.env` 并与沙箱隔离，详见 §5.2.2） | `src/config/env.py`, `src/server/services/webhook_client.py` | 启动导入一次 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `APNS_KEY_ID` | `.env.example`, `src/config/env.py` | **[网页开放]** APNs（Apple Push Notification service，苹果推送通知服务）10 位密钥标识（属于 `apns` 四键必填组） | `src/config/env.py`, `src/server/services/push/{config,apns,notify}.py`, `hook_jobs.py` | 经 `get_credential_group("apns")` 成组读取；刷新时 `replace_apns_client()` 将旧实例标为退役（在途单次 HTTP/2 发送跑完后关闭，已持旧实例但尚未发送或正在排队的调用转交新客户端或按清钥终止） | 当前进程**立即生效**，其余进程经 Redis 通知（60 秒轮询兜底）收敛 | 否（移动端推送选填） |
| `APNS_TEAM_ID` | `.env.example`, `src/config/env.py` | **[网页开放]** Apple 开发者团队 10 位 Team ID（属于 `apns` 四键必填组） | `src/config/env.py`, `src/server/services/push/{config,apns}.py` | 同上 | 当前进程**立即生效**，其余进程经 Redis 通知收敛 | 否 |
| `APNS_PRIVATE_KEY` | `.env.example`, `src/config/env.py` | **[网页开放]** APNs `.p8` ECDSA P-256（椭圆曲线数字签名算法）私钥 PEM（Privacy-Enhanced Mail，隐私增强邮件密钥编码格式）正文（多行密文录入，与沙箱隔离） | `src/config/env.py`, `src/server/services/push/{config,apns}.py` | 同上 | 当前进程**立即生效**，其余进程经 Redis 通知收敛 | 否 |
| `APNS_PRIVATE_KEY_PATH` | `.env.example`, `src/config/env.py` | **[剔除网页编辑 · 留归 `.env`]** APNs 私钥服务器本地文件路径（保持 `push/config.py` 原有按需读文件行为；若 `.env` 设本项则整组锁定网页 `apns` 只读，详见 §5.2.2） | `src/config/env.py`, `src/server/services/push/config.py` | 仅接受 `.env` 启动环境提供并按需读取本地文件 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `APNS_BUNDLE_IDS` | `.env.example`, `src/config/env.py` | **[网页开放]** 允许接收苹果推送的客户端 Bundle ID（应用包唯一标识）逗号分隔列表（属于 `apns` 四键必填组） | `src/config/env.py`, `src/server/services/push/{config,apns}.py`, `push_devices.py` | 同上 | 当前进程**立即生效**，其余进程经 Redis 通知收敛 | 否 |
| `SENTRY_DSN` | `src/observability/sentry.py` | **[剔除网页编辑 · 留归 `.env`]** 后端异常监控接入 DSN（Data Source Name，数据源连接地址，含上报凭证并决定全实例异常堆栈外发去向；固定在 `.env` 由启动期 `init_sentry()` 统一保持隐私脱敏与集成白名单，详见 §5.2.2） | `src/observability/sentry.py` | 工作进程启动 `lifespan` 调用 `init_sentry()` 一次 | 修改 `.env` 后重建 `backend` 容器 | 否（可选服务端运维监控） |
| `SENTRY_ENVIRONMENT` | `src/observability/sentry.py` | **[剔除网页编辑 · 留归 `.env`]** 后端上报 Sentry（异常监控服务）的环境名称标签（仅随 `SENTRY_DSN` 启动初始化生效，整组留归 `.env`，详见 §5.2.2） | `src/observability/sentry.py` | 随 `init_sentry()` 启动读取一次 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `SENTRY_ORG` | `src/observability/sentry.py` | **[剔除网页编辑 · 留归 `.env`]** Sentry 组织短标识（仅在 `SENTRY_DSN` 已启用且内部工单能力开启时拼接异常检索链接，随 `sentry` 组留归 `.env`，详见 §5.2.2） | `src/observability/sentry.py:sentry_issues_url` | 后端生成内部工单链接时在 `_enabled` 前提下读取 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `LANGSMITH_TRACING` | `.env.example`, `src/dalton/capabilities.py` | **[剔除网页编辑 · 留归 `.env`]** LangSmith 模型调用链路追踪总开关（决定全实例提示词外发，且现行 SDK 缓存、默认追踪器回退与反馈单例尚待按修订号闭环改造；`.env` 开启时自动暂停 Google 与飞书个人日历连接器就绪态，详见 §5.2.2） | `src/observability/{langsmith_tracer,langsmith_feedback}.py`, `src/dalton/capabilities.py` | 进程环境与 SDK 缓存读取，能力接口实时评估 Google/飞书日历互斥态 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `LANGSMITH_API_KEY` | `.env.example` | **[剔除网页编辑 · 留归 `.env`]** LangSmith 平台追踪上报 API 密钥（随 `langsmith` 组留归 `.env` 并与沙箱隔离，详见 §5.2.2） | LangChain / LangSmith 运行时 | 进程启动加载 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `LANGSMITH_PROJECT` | `.env.example` | **[剔除网页编辑 · 留归 `.env`]** LangSmith 归属项目名称（进程级缓存于 `langsmith.utils` 与 `langsmith_feedback`，随 `langsmith` 组留归 `.env`，详见 §5.2.2） | LangChain / LangSmith 运行时、`langsmith_feedback.py` | 进程启动加载并缓存 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `LANGSMITH_ENDPOINT` | `.env.example` | **[剔除网页编辑 · 留归 `.env`]** 自托管或专属区域 LangSmith 接口根地址（决定全实例对话轨迹与追踪密钥外发目的地，留归 `.env`，详见 §5.2.2） | LangChain / LangSmith 运行时 | 进程启动加载 | 修改 `.env` 后重建 `backend` 容器 | 否 |

#### B5. 消息渠道机器人集成凭据与运行期开关（第 3 批定稿，18 项：网页开放 16 项、留归环境 2 项）

> **与网关拓扑、部署形态及生效方式边界**：`CHANNEL_GATEWAY_URL` 及网关监听端口、启动模式（`incoming` / `outgoing`）、后端回连地址与宿主机环境文件路径共 9 项留在 A6 服务器环境；当前独立核心版打包已裁剪 `integrations/dalton-channel-gateway/`（见 `docs/dalton/features/standalone-core.md` Phase ③），故 B5 网页开放的 16 项统一限定 `profiles={EVERFLOW}`。布尔开关统一采用「开 `"true"` / 关 `"false"` / 恢复默认删行」三态存储；纯后端读取项保存后立即生效，网关读取项由网关启动时经 `POST /api/v1/dalton/channels/internal/runtime-credentials` 拉取一次生效，网页保存后通过 `gateway_hint` 提示重启网关（双模式运行期热重连列入 §9 留待排期）。

| 变量名 | 来源 | 用途与第 3 批定稿处置 | 谁读取 | 读取时机 | 改动后生效方式 | 核心安装是否需要 |
|---|---|---|---|---|---|---|
| `DALTON_CAP_CHANNEL_GATEWAY` | `src/dalton/capabilities.py` | **[网页开放]** 消息渠道网关父能力总开关（关闭写 `"false"`，优先覆盖 `CHANNEL_GATEWAY_URL` 兼容开启与 Everflow 默认值） | `src/dalton/capabilities.py` | 每次请求动态求值 | 后端**立即生效**；网关在下次重启时读取（页面提示重启网关） | 否（渠道网关当前仅属 Everflow） |
| `DALTON_CAP_CHANNEL_FEISHU` | `src/dalton/capabilities.py` | **[网页开放]** 飞书机器人与卡片通知子能力开关（`effective_capabilities()` 保持纯开关与父能力求值，网页显式写 `"true"` 时由 `store.py` 校验 `feishu_app` 成对凭据已就绪） | `src/dalton/capabilities.py` | 每次请求动态求值 | 后端**立即生效**；网关在下次重启时读取（页面提示重启网关） | 否 |
| `DALTON_CAP_CHANNEL_DISCORD` | `src/dalton/capabilities.py` | **[网页开放]** Discord 机器人频道与私信子能力开关（`effective_capabilities()` 保持纯开关求值以保留未配令牌时的结构化返回，网页显式写 `"true"` 时由 `store.py` 校验 `DALTON_DISCORD_BOT_TOKEN` 已配置） | `src/dalton/capabilities.py` | 每次请求动态求值 | 后端**立即生效**；网关在下次重启时读取（页面提示重启网关） | 否 |
| `DALTON_CAP_CHANNEL_WEIXIN` | `src/dalton/capabilities.py` | **[网页开放]** 微信机器人子能力开关（关闭写 `"false"`） | `src/dalton/capabilities.py` | 每次请求动态求值 | 后端**立即生效**；网关在下次重启时读取（页面提示重启网关） | 否 |
| `WEB_BASE_URL` | `channel-gateway/src/config.ts:150` | **[网页开放]** 渠道网关消息卡片拼接网页跳转链接的前端根地址（未配置时后端启动拉取接口回退返回 `PUBLIC_APP_URL`） | `integrations/dalton-channel-gateway` | 网关进程启动拉取一次 | 页面提示**重启渠道网关后生效**（`gateway_hint`） | 否 |
| `DALTON_STATUS_FEEDBACK_ENABLED` | `channel-gateway/src/config.ts:211` | **[网页开放]** 渠道对话过程中是否推送思考/工具执行进度卡片总开关（默认 `true`） | `integrations/dalton-channel-gateway` | 网关进程启动拉取一次 | 页面提示**重启渠道网关后生效**（`gateway_hint`） | 否 |
| `DALTON_FEISHU_ENABLED` | `channel-gateway/src/config.ts:192` | **[网页开放]** 渠道网关侧启用飞书适配器开关 | `integrations/dalton-channel-gateway` | 网关进程启动拉取一次 | 页面提示**重启渠道网关后生效**（`gateway_hint`） | 否 |
| `DALTON_FEISHU_STATUS_FEEDBACK_ENABLED` | `channel-gateway/src/config.ts:214` | **[网页开放]** 飞书渠道进度状态反馈子开关（默认 `true`） | `integrations/dalton-channel-gateway` | 网关进程启动拉取一次 | 页面提示**重启渠道网关后生效**（`gateway_hint`） | 否 |
| `FEISHU_SEND_CARD_TIMEOUT_S` | `src/dalton/settings.py:2067` | **[网页开放]** 后端发送飞书消息卡片超时秒数（浮点 `1..300`，默认 `15.0`） | `src/dalton/settings.py` | 每次发送卡片时读取 | 网页保存后后端**立即热生效** | 否 |
| `DALTON_DISCORD_ENABLED` | `channel-gateway/src/config.ts:200` | **[网页开放]** 渠道网关侧启用 Discord 机器人连接开关 | `integrations/dalton-channel-gateway` | 网关进程启动拉取一次 | 页面提示**重启渠道网关后生效**（`gateway_hint`） | 否 |
| `DALTON_DISCORD_BOT_TOKEN` | `channel-gateway/src/config.ts:172`, `src/dalton/app/router.py:3397`, `src/dalton/database/data_task_notifications.py:154` | **[网页开放]** Discord 机器人令牌（归属 `"discord_bot"` 组，拒绝携带 `"Bot "` 前缀或空白；后端频道核验与网关收发消息共用，纳入 `DEPLOYMENT_SECRET_ENV_NAMES` 脱敏隔离） | `src/dalton/app/router.py:3397`, `data_task_notifications.py:154`, `channel-gateway` | 后端经 `get_credential_group("discord_bot")` 每次读取；网关启动拉取一次 | 后端**立即热生效**；网关按页面提示**重启后生效**（`gateway_hint`） | 否 |
| `DALTON_DISCORD_APPLICATION_ID` | `channel-gateway/src/config.ts:261`, `channels/discord/index.ts:290` | **[网页开放]** Discord 应用 Application ID（5–22 位数字 Snowflake，归属 `"discord_bot"` 组选填伙伴键；网关启动连接时核对 `READY` 事件与 `/oauth2/applications/@me` 身份以启用原生交互，斜杠命令注册由离线 CLI `native-commands/cli.ts` 执行） | `integrations/dalton-channel-gateway` | 网关进程启动拉取并核验一次 | 页面提示**重启渠道网关后生效**（`gateway_hint`） | 否 |
| `DALTON_DISCORD_STATUS_FEEDBACK_ENABLED` | `channel-gateway/src/config.ts:217` | **[网页开放]** Discord 渠道进度反馈消息子开关（默认 `true`） | `integrations/dalton-channel-gateway` | 网关进程启动拉取一次 | 页面提示**重启渠道网关后生效**（`gateway_hint`） | 否 |
| `DALTON_WEIXIN_ENABLED` | `channel-gateway/src/config.ts:264` | **[网页开放]** 渠道网关侧启用微信 iLink 协议连接开关（仅 `incoming` 模式有效） | `integrations/dalton-channel-gateway` | 网关进程启动拉取一次 | 页面提示**重启渠道网关后生效**（`gateway_hint`） | 否 |
| `DALTON_WEIXIN_API_BASE_URL` | `channel-gateway/src/config.ts:269`, `weixin/types.ts:15` | **[剔除网页编辑 · 留归 `.env`]** 微信 iLink 上游官方协议地址（代码硬锁腾讯官方域名白名单且请求头携带 `Bearer <bot_token>`，保留在网关环境） | `integrations/dalton-channel-gateway` | 网关进程启动一次 | 修改环境后重启渠道网关 | 否 |
| `DALTON_WEIXIN_CDN_BASE_URL` | `channel-gateway/src/config.ts:275`, `weixin/types.ts:20` | **[剔除网页编辑 · 留归 `.env`]** 微信媒体文件官方 CDN（内容分发网络）基础地址（代码硬锁腾讯官方 CDN 域名白名单，保留在网关环境） | `integrations/dalton-channel-gateway` | 网关进程启动一次 | 修改环境后重启渠道网关 | 否 |
| `DALTON_WEIXIN_STATUS_FEEDBACK_ENABLED` | `channel-gateway/src/config.ts:220` | **[网页开放]** 微信渠道处理进度提示子开关（默认 `true`） | `integrations/dalton-channel-gateway` | 网关进程启动拉取一次 | 页面提示**重启渠道网关后生效**（`gateway_hint`） | 否 |
| `DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS` | `src/dalton/settings.py:1537` | **[网页开放]** 单实例允许同时在线绑定的微信账号数量上限（整数 `1..5000`，默认 `200`） | `src/dalton/settings.py` | 每次扫码绑定校验时读取 | 网页保存后后端**立即热生效** | 否 |

#### B6. 部署级兜底 LLM、Embedding 与语音转写（Whisper）密钥及参数（第 4 批定稿，38 项：网页开放 36 项、兼容别名 2 项）

> **与 BYOK（Bring Your Own Key，自带模型密钥）分工及简化边界**：日常团队对话模型推荐管理员在 **「设置 → 团队管理 → 模型与供应商」** 配置团队共享密钥，或由成员配置个人 BYOK；下表中的部署级模型密钥作为**后台任务、向量归档及无个人密钥时的部署级默认路由兜底**，并按已配凭据从模型目录动态选用首个可用的按量 API 模型。OpenAI / Anthropic、向量嵌入与 Whisper 的自定义基础端点地址（`OPENAI_BASE_URL`、`OPENAI_API_BASE`、`ANTHROPIC_BASE_URL`、`ANTHROPIC_API_URL`、`DALTON_EMBEDDING_BASE_URL`、`DALTON_WHISPER_API_BASE_URL`）均不开放网页编辑、保留在 A6 `.env`，LLM 探测只打模型目录里的官方地址，向量与 Whisper 探测只读取环境地址。Everflow 生产转写固定使用宿主机 `seed_asr`（C2），故 4 项 `DALTON_WHISPER_*` 随 `TRANSCRIPTION` 能力加 Whisper 工作器谓词展示，采用容器启动拉取加 `transcription_hint` 重启提示（运行期轮询热轮换列入 §9 留待排期）。

| 变量名 | 来源 | 用途与第 4 批定稿处置 | 谁读取 | 读取时机 | 改动后生效方式 | 核心安装是否需要 |
|---|---|---|---|---|---|---|
| `ANTHROPIC_API_KEY` | `.env.core.example`, `.env.example`, `providers.json` | **[网页开放]** Anthropic（Claude 系列模型）官方 API 密钥 | `src/llms/llm.py:_resolve_api_key` | 每次构造模型客户端时动态读取 `os.getenv` | 网页保存后**立即热生效** | 选填（可在模型页或此处填任一按量 API 密钥） |
| `OPENAI_API_KEY` | `.env.core.example`, `.env.example`, `providers.json` | **[网页开放]** OpenAI 官方 API 密钥（向 Whisper 回退仅限目标主机为官方 `api.openai.com`） | `src/llms/llm.py`, `src/dalton/embeddings/config.py`, `whisper_worker.py` | 后端每次构造客户端动态读取；转写容器从自身环境读取 | 后端**立即热生效**；转写容器修改 `.env` 后重建转写容器生效 | 选填 |
| `GEMINI_API_KEY` | `.env.core.example`, `.env.example`, `providers.json`, `web_providers.json` | **[网页开放]** Google Gemini 模型、向量嵌入及 Gemini 联网搜索复用密钥 | `src/llms/llm.py`, `embeddings/config.py`, `tools/web/` | 每次调用时动态读取（在 `catalog.py` 按 `name` 去重合并，见 §2.1） | 网页保存后**立即热生效** | 选填 |
| `DEEPSEEK_API_KEY` | `.env.core.example`, `.env.example`, `providers.json`, `web_providers.json` | **[网页开放]** DeepSeek 官方模型推理密钥 | `src/llms/llm.py` | 每次构造客户端时动态读取 | 网页保存后**立即热生效** | 选填 |
| `XAI_API_KEY` | `.env.core.example`, `providers.json` | **[网页开放]** xAI（Grok 系列模型）官方 API 密钥 | `src/llms/llm.py` | 每次构造客户端时动态读取 | 网页保存后**立即热生效** | 选填 |
| `ZAI_API_KEY` | `.env.core.example`, `.env.example`, `providers.json` | **[网页开放]** 智谱 Z.ai（GLM 系列模型）海外标准接口密钥 | `src/llms/llm.py` | 每次构造客户端时动态读取 | 网页保存后**立即热生效** | 选填 |
| `ZAI_CODING_API_KEY` | `src/llms/manifest/providers.json` | **[网页开放]** 智谱海外 Coding 套餐专用密钥 | `src/llms/llm.py` | 每次构造客户端时动态读取 | 网页保存后**立即热生效** | 选填 |
| `ZAI_CN_API_KEY` | `src/llms/manifest/providers.json` | **[网页开放]** 智谱国内版（bigmodel.cn）标准接口密钥 | `src/llms/llm.py` | 每次构造客户端时动态读取 | 网页保存后**立即热生效** | 选填 |
| `ZAI_CN_CODING_API_KEY` | `src/llms/manifest/providers.json` | **[网页开放]** 智谱国内版 Coding 套餐专用密钥 | `src/llms/llm.py` | 每次构造客户端时动态读取 | 网页保存后**立即热生效** | 选填 |
| `MINIMAX_API_KEY` | `.env.core.example`, `.env.example`, `providers.json` | **[网页开放]** MiniMax 标准推理接口密钥 | `src/llms/llm.py` | 每次构造客户端时动态读取 | 网页保存后**立即热生效** | 选填 |
| `MINIMAX_CODING_API_KEY` | `src/llms/manifest/providers.json` | **[网页开放]** MiniMax 海外 Coding 套餐专用密钥 | `src/llms/llm.py` | 每次构造客户端时动态读取 | 网页保存后**立即热生效** | 选填 |
| `MINIMAX_CN_CODING_API_KEY` | `src/llms/manifest/providers.json` | **[网页开放]** MiniMax 国内 Coding 套餐专用密钥 | `src/llms/llm.py` | 每次构造客户端时动态读取 | 网页保存后**立即热生效** | 选填 |
| `MOONSHOT_API_KEY` | `src/llms/manifest/providers.json` | **[网页开放]** 月之暗面（Kimi 系列模型）标准接口密钥 | `src/llms/llm.py` | 每次构造客户端时动态读取 | 网页保存后**立即热生效** | 选填 |
| `MOONSHOT_CODING_API_KEY` | `src/llms/manifest/providers.json` | **[网页开放]** Kimi 海外 Coding 套餐密钥 | `src/llms/llm.py` | 每次构造客户端时动态读取 | 网页保存后**立即热生效** | 选填 |
| `MOONSHOT_CN_CODING_API_KEY` | `src/llms/manifest/providers.json` | **[网页开放]** Kimi 国内 Coding 套餐密钥 | `src/llms/llm.py` | 每次构造客户端时动态读取 | 网页保存后**立即热生效** | 选填 |
| `DASHSCOPE_API_KEY` | `src/llms/manifest/providers.json` | **[网页开放]** 阿里云百炼（通义千问 Qwen 国内站）接口密钥 | `src/llms/llm.py` | 每次构造客户端时动态读取 | 网页保存后**立即热生效** | 选填 |
| `DASHSCOPE_API_KEY_INT` | `src/llms/manifest/providers.json` | **[网页开放]** 阿里云百炼国际站接口密钥 | `src/llms/llm.py` | 每次构造客户端时动态读取 | 网页保存后**立即热生效** | 选填 |
| `VOLCENGINE_API_KEY` | `src/dalton/llm/native_overlay.json` | **[网页开放]** 火山方舟（豆包大模型）接口密钥 | `src/llms/llm.py` | 每次构造客户端时动态读取 | 网页保存后**立即热生效** | 选填 |
| `OPENROUTER_API_KEY` | `src/llms/manifest/providers.json` | **[网页开放]** OpenRouter 聚合模型路由平台密钥 | `src/llms/llm.py` | 每次构造客户端时动态读取 | 网页保存后**立即热生效** | 选填 |
| `OPENCODE_API_KEY` | `src/llms/manifest/providers.json` | **[网页开放]** OpenCode 推理服务密钥 | `src/llms/llm.py` | 每次构造客户端时动态读取 | 网页保存后**立即热生效** | 选填 |
| `GROQ_API_KEY` | `src/llms/manifest/providers.json` | **[网页开放]** Groq 高速推理云接口密钥 | `src/llms/llm.py` | 每次构造客户端时动态读取 | 网页保存后**立即热生效** | 选填 |
| `CEREBRAS_API_KEY` | `src/llms/manifest/providers.json` | **[网页开放]** Cerebras 高速推理云接口密钥 | `src/llms/llm.py` | 每次构造客户端时动态读取 | 网页保存后**立即热生效** | 选填 |
| `DALTON_CAP_CONVERSATION_ARCHIVE` | `src/dalton/capabilities.py` | **[网页开放]** 历史对话语义归档与检索能力开关（Everflow 默认开启，核心版默认关闭；三态存 `"true"` / `"false"` / 删行） | `src/dalton/capabilities.py` | 每次请求动态求值 | 网页切换后**立即热生效** | 选填（核心版默认关闭） |
| `DALTON_EMBEDDING_PROVIDER` | `src/dalton/embeddings/config.py` | **[网页开放]** 向量嵌入服务提供商（`gemini` 或 `openai` 兼容端点） | `src/dalton/embeddings/config.py` | 每次生成嵌入请求时读取 | 网页保存后**立即热生效** | 选填 |
| `DALTON_EMBEDDING_MODEL` | `src/dalton/embeddings/config.py` | **[网页开放]** 向量嵌入模型逻辑名称 | `src/dalton/embeddings/config.py` | 每次生成嵌入请求时读取 | 网页保存后**立即热生效**（改维度需重建索引） | 选填 |
| `DALTON_EMBEDDING_API_MODEL` | `src/dalton/embeddings/config.py` | **[网页开放]** 发送给上游向量接口的实际型号覆盖名 | `src/dalton/embeddings/config.py` | 每次生成嵌入请求时读取 | 网页保存后**立即热生效** | 选填 |
| `DALTON_EMBEDDING_DIMENSIONS` | `src/dalton/embeddings/config.py` | **[网页开放]** 向量维度大小（整数 `1..4000`，须与既有向量索引元数据一致） | `src/dalton/embeddings/config.py` | 每次生成嵌入请求时读取 | 网页保存后生效（既有索引锁维度） | 选填 |
| `DALTON_EMBEDDING_API_KEY` | `src/dalton/embeddings/config.py` | **[网页开放]** 向量嵌入服务专用 API 密钥（缺省时回退对应厂商密钥） | `src/dalton/embeddings/config.py` | 每次生成嵌入请求时读取 | 网页保存后**立即热生效** | 选填 |
| `DALTON_EMBEDDING_TASK_TYPE_DOC` | `src/dalton/embeddings/config.py`, `conversations/embedder.py` | **[网页开放]** 文档入库阶段传给向量嵌入接口的 `task_type` 参数覆盖 | `src/dalton/embeddings/config.py`, `embedder.py` | 每次生成嵌入请求时读取 | 网页保存后**立即热生效** | 选填 |
| `DALTON_EMBEDDING_TASK_TYPE_QUERY` | `src/dalton/embeddings/config.py`, `conversations/embedder.py` | **[网页开放]** 检索查询阶段传给向量嵌入接口的 `task_type` 参数覆盖 | `src/dalton/embeddings/config.py`, `embedder.py` | 每次生成嵌入请求时读取 | 网页保存后**立即热生效** | 选填 |
| `DALTON_EMBED_MAX_CONCURRENCY` | `src/dalton/embeddings/client.py:67` | **[网页开放]** 向量嵌入客户端单进程最大并发请求数（整数 `1..16`） | `src/dalton/embeddings/client.py` | 每次调用时解析 | 网页保存后**立即热生效** | 选填 |
| `GOOGLE_API_KEY` | `src/dalton/embeddings/config.py:131` | **[兼容别名]** `GEMINI_API_KEY` 在 Google SDK 侧的兼容回退密钥名（`.env` 非空时锁定 `gemini_llm` 只读） | `src/dalton/embeddings/config.py` | 每次调用时读取 | 网页统一写 `GEMINI_API_KEY`，本项保留 `.env` 只读兼容 | 否 |
| `DALTON_CAP_TRANSCRIPTION` | `src/dalton/capabilities.py` | **[网页开放]** 音视频会议录音转写能力总开关（开启写 `"true"` 时校验转写对象存储与 `DALTON_TRANSCRIPTION_TOKEN` 已就绪；三态存 `"true"` / `"false"` / 删行） | `src/dalton/capabilities.py` | 每次请求动态求值 | 底座就绪时网页切换**后端立即热生效** | 选填 |
| `DALTON_TRANSCRIPTION_ENABLED` | `.env.core.example`, `src/dalton/capabilities.py:238` | **[兼容别名]** 转写功能旧版环境布尔别名（`DALTON_CAP_TRANSCRIPTION` 优先级更高，`.env` 非空时作为兼容锁检测项） | `src/dalton/settings.py`, `capabilities.py` | 每次读取配置时 | 网页统一维护 `DALTON_CAP_TRANSCRIPTION`，本项保留 `.env` 只读兼容 | 否 |
| `DALTON_WHISPER_API_KEY` | `.env.core.example`, `whisper_worker.py:90` | **[网页开放 · Whisper 工作器]** Whisper 兼容语音识别服务专用 API 密钥（纳入 `DEPLOYMENT_SECRET_ENV_NAMES` 脱敏隔离） | `src/dalton/transcription_service/whisper_worker.py` | `transcription` 容器启动经内部接口拉取一次 | 页面提示**重启 `transcription` 容器生效**（清钥重启后存量磁盘任务仍支持只读查状态/取结果） | 按需（开启转写时填写） |
| `DALTON_WHISPER_MODEL` | `.env.core.example`, `whisper_worker.py:79` | **[网页开放 · Whisper 工作器]** Whisper 转写模型名（默认 `whisper-1`） | `src/dalton/transcription_service/whisper_worker.py` | 同上 | 页面提示**重启 `transcription` 容器生效**（`transcription_hint`） | 选填（默认 `whisper-1`） |
| `DALTON_WHISPER_RESPONSE_FORMAT` | `src/dalton/transcription_service/whisper_worker.py:82` | **[网页开放 · Whisper 工作器]** Whisper 接口返回格式（默认 `verbose_json`） | `src/dalton/transcription_service/whisper_worker.py` | 同上 | 页面提示**重启 `transcription` 容器生效**（`transcription_hint`） | 选填 |
| `DALTON_WHISPER_ALLOW_NO_AUTH` | `src/dalton/transcription_service/whisper_worker.py:88` | **[网页开放 · Whisper 工作器]** 允许调用授信自建免鉴权 Whisper 端点开关（三态布尔；开启时须在 `.env` 配置 `DALTON_WHISPER_API_BASE_URL` 且请求省略 `Authorization` 头） | `src/dalton/transcription_service/whisper_worker.py` | 同上 | 页面提示**重启 `transcription` 容器生效**（`transcription_hint`） | 选填 |

---

### 1.4 C 类：Everflow 生产与托管平台专属（留在生产 `.env` / 宿主机配置，共 94 项）

> **治理准则**：C 类变量绑定在 Everflow 单机宿主机 `researchdata_bridge.py`、私有商业数据授权、Supabase 托管认证准入、宿主机 `launchd`（macOS 系统守护进程管理器）运维脚本或上游 Ginlix 多租户云平台上。核心安装（`DALTON_PROFILE=core`）通过 `src.dalton.profile` 与 `src.dalton.capabilities` 默认关闭并隐去，这些变量继续留在 Everflow 生产 `.env` 与 `~/.config/dalton/*.env`。

#### C1. Everflow 宿主机研究桥（`researchdata_bridge`）与专有数据源能力开关（37 项；11-28 停用代码清理删去 3 项）

| 变量名 | 来源 | 用途 | 谁读取 | 读取时机 | 改动后生效方式 | 核心安装是否需要 |
|---|---|---|---|---|---|---|
| `DALTON_CAP_RESEARCHDATA_BRIDGE` | `src/dalton/capabilities.py` | Everflow 宿主机私有研究桥父能力开关 | `src/dalton/capabilities.py` | 每次请求动态求值 | 修改 `.env` 后重建 `backend` 容器 | 否（核心默认关闭） |
| `DALTON_CAP_ALPHAENGINE` | `src/dalton/capabilities.py` | AlphaEngine 专有研报检索能力开关 | `src/dalton/capabilities.py` | 每次请求动态求值 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `DALTON_CAP_GUIDEPOINT` | `src/dalton/capabilities.py` | Guidepoint 专家访谈库检索能力开关 | `src/dalton/capabilities.py` | 每次请求动态求值 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `DALTON_CAP_COMPANY_WIKI` | `src/dalton/capabilities.py` | 内部公司知识库（Company Wiki）入库与检索开关 | `src/dalton/capabilities.py` | 每次请求动态求值 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `DALTON_CAP_SALES_NOTES` | `src/dalton/capabilities.py` | 卖方销售纪要入库与检索能力开关 | `src/dalton/capabilities.py` | 每次请求动态求值 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `DALTON_CAP_TMTB` | `src/dalton/capabilities.py` | TMT 行业通讯专有源能力开关 | `src/dalton/capabilities.py` | 每次请求动态求值 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `DALTON_CAP_FUNDA_AI` | `src/dalton/capabilities.py` | Funda AI 基本面数据库能力开关 | `src/dalton/capabilities.py` | 每次请求动态求值 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `DALTON_CAP_FEISHU_DOCS` | `src/dalton/capabilities.py` | 经研究桥读写内部飞书云文档与知识库能力开关 | `src/dalton/capabilities.py` | 每次请求动态求值 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `DALTON_CAP_DATA_JOBS` | `src/dalton/capabilities.py` | Everflow 内部 42 项定时数据采集巡检任务开关 | `src/dalton/capabilities.py` | 每次请求与调度器启动读取 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `DALTON_CAP_FUND_AUTOMATIONS` | `src/dalton/capabilities.py` | 基金内部早报与持仓跟踪专属工作流开关 | `src/dalton/capabilities.py` | 每次请求动态求值 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `DALTON_CAP_PROBLEM_REPORTS` | `src/dalton/capabilities.py` | 内部智能体问题工单上报工具 `report_issue` 开关 | `src/dalton/capabilities.py` | 每次请求动态求值 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `DALTON_CAP_NATIVE_OAUTH_SYNC` | `src/dalton/capabilities.py` | 内部订阅制模型（`*-oauth`）账号池同步能力开关 | `src/dalton/capabilities.py` | 每次请求与加载模型覆盖层时 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `DALTON_RESEARCHDATA_URL` | `src/dalton/settings.py`, `plugins/dalton_data/mcp.json` | 宿主机 `researchdata_bridge` MCP 服务端点地址 | `src/dalton/settings.py`, `plugins/dalton_data/mcp.json` | 每次解析地址与加载插件时 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `DALTON_BRIDGE_URL` | `src/dalton/settings.py`, `capabilities.py` | 宿主机研究桥 HTTP 根地址 | `src/dalton/settings.py` | 每次调用桥接接口时 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `DALTON_BRIDGE_MCP_URL` | `src/dalton/autonomy/probes/cnhk.py` | 研究桥 MCP 探测地址覆盖 | `src/dalton/autonomy/probes/cnhk.py` | 每次健康巡检时 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `DALTON_BRIDGE_PORT` | `src/dalton/settings.py`, `researchdata_bridge.py` | 宿主机研究桥监听端口（默认 `8960`） | `src/dalton/settings.py`, `researchdata_bridge.py` | 桥接进程启动一次 | 重启宿主机桥接守护进程并重建 `backend` 容器 | 否 |
| `DALTON_BRIDGE_TOKEN` | `src/dalton/settings.py`, `plugins/dalton_data/mcp.json` | 后端与沙箱访问宿主机研究桥的 Bearer 鉴权令牌 | `src/dalton/settings.py`, `researchdata_bridge.py` | 桥接启动加载 + 后端每次读取 | 重启宿主机桥接守护进程并重建 `backend` 容器 | 否 |
| `DALTON_BRIDGE_ADMIN_TOKEN` | `src/dalton/settings.py`, `researchdata_bridge.py` | 研究桥高权限管理与运维接口专用令牌 | `src/dalton/settings.py`, `researchdata_bridge.py` | 同上 | 重启宿主机桥接守护进程并重建 `backend` 容器 | 否 |
| `DALTON_DATA_JOBS_ENABLED` | `src/dalton/settings.py` | 内部数据采集调度器旧版兼容开关 | `src/dalton/settings.py`, `data_jobs/scheduler.py` | 启动一次 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `DALTON_DATA_TASK_MIN_FREE_MEM_MB` | `src/dalton/settings.py` | 触发宿主机数据任务前的最小可用内存保护阈值 | `src/dalton/settings.py` | 每次调度前检查 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `DALTON_COVERAGE_UNITS_ENABLED` | `src/dalton/settings.py`, `docker-compose.dalton.yml` | 内部研究员行业覆盖组管理开关 | `src/dalton/settings.py` | 每次请求读取 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `DALTON_PROBLEM_REPORTS_ENABLED` | `src/dalton/settings.py` | `DALTON_CAP_PROBLEM_REPORTS` 的兼容开关别名 | `src/dalton/settings.py` | 每次请求读取 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `DALTON_HOME_WORKSPACE_ALIASES` | `src/dalton/settings.py` | Everflow 历史主工作区名称兼容映射表 | `src/dalton/settings.py` | 每次解析工作区时 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `DALTON_AUDIT_CACHE_KEY` | `src/dalton/settings.py` | 内部审计缓存键版本盐值 | `src/dalton/settings.py` | 每次读写缓存时 | 修改 `.env` 后重建 `backend` 容器 | 否 |
| `DALTON_BRIDGE_HOST` | `scripts/dalton/researchdata_bridge.py` | 宿主机研究桥守护进程绑定地址（默认 `127.0.0.1`） | `scripts/dalton/researchdata_bridge.py` | 桥接进程启动一次 | 重启宿主机桥接进程 | 否 |
| `DALTON_BRIDGE_MAX_INFLIGHT` | `scripts/dalton/researchdata_bridge.py:1367` | 宿主机研究桥全局最大在途请求并发上限 | `scripts/dalton/researchdata_bridge.py` | 桥接进程启动一次 | 重启宿主机桥接进程 | 否 |
| `DALTON_BRIDGE_MAX_INFLIGHT_PER_CALLER` | `scripts/dalton/researchdata_bridge.py` | 宿主机研究桥单个调用方最大并发请求数 | `scripts/dalton/researchdata_bridge.py` | 桥接进程启动一次 | 重启宿主机桥接进程 | 否 |
| `DALTON_BRIDGE_MAX_INFLIGHT_UNSIGNED` | `scripts/dalton/researchdata_bridge.py` | 宿主机研究桥未携带调用者身份签名的请求并发上限 | `scripts/dalton/researchdata_bridge.py` | 桥接进程启动一次 | 重启宿主机桥接进程 | 否 |
| `DALTON_BRIDGE_AUTOMATION_RESERVED` | `scripts/dalton/researchdata_bridge.py` | 宿主机研究桥为定时自动化预留的并发槽位数 | `scripts/dalton/researchdata_bridge.py` | 桥接进程启动一次 | 重启宿主机桥接进程 | 否 |
| `DALTON_BRIDGE_CALLER_BUDGET_S` | `scripts/dalton/researchdata_bridge.py` | 宿主机研究桥单调用方执行时间预算秒数 | `scripts/dalton/researchdata_bridge.py` | 桥接进程启动一次 | 重启宿主机桥接进程 | 否 |
| `DALTON_BRIDGE_FANOUT_GRACE_S` | `scripts/dalton/researchdata_bridge.py` | 宿主机研究桥并发扇出宽限秒数 | `scripts/dalton/researchdata_bridge.py` | 桥接进程启动一次 | 重启宿主机桥接进程 | 否 |
| `DALTON_BRIDGE_EMBED_MAX_INFLIGHT` | `scripts/dalton/researchdata_bridge.py` | 宿主机研究桥本机向量嵌入并发槽位上限 | `scripts/dalton/researchdata_bridge.py` | 桥接进程启动一次 | 重启宿主机桥接进程 | 否 |
| `DALTON_BRIDGE_EMBED_MAX_BYTES` | `scripts/dalton/researchdata_bridge.py` | 宿主机研究桥单次向量嵌入请求体最大字节数 | `scripts/dalton/researchdata_bridge.py` | 桥接进程启动一次 | 重启宿主机桥接进程 | 否 |
| `DALTON_BRIDGE_CACHE_DIR` | `scripts/dalton/researchdata_bridge.py` | 宿主机研究桥本地检索缓存目录路径 | `scripts/dalton/researchdata_bridge.py` | 桥接进程启动一次 | 重启宿主机桥接进程 | 否 |
| `DALTON_BRIDGE_USAGE_FILE` | `scripts/dalton/researchdata_bridge.py` | 宿主机研究桥调用计量日志文件路径 | `scripts/dalton/researchdata_bridge.py` | 桥接进程启动一次 | 重启宿主机桥接进程 | 否 |
| `DALTON_BRIDGE_ASR_DISABLED` | `scripts/dalton/researchdata_bridge.py` | 禁用宿主机研究桥内嵌旧版语音识别路由开关 | `scripts/dalton/researchdata_bridge.py` | 桥接进程启动一次 | 重启宿主机桥接进程 | 否 |
| `DALTON_BRIDGE_SUBPROCESS_PROXY` | `scripts/dalton/researchdata_bridge.py` | 宿主机研究桥拉起数据采集子进程时注入的代理地址 | `scripts/dalton/researchdata_bridge.py` | 桥接拉起子进程时读取 | 重启宿主机桥接进程 | 否 |

#### C2. Everflow Supabase 认证、内部负责人标识与专有连接器（26 项）

| 变量名 | 来源 | 用途 | 谁读取 | 读取时机 | 改动后生效方式 | 核心安装是否需要 |
|---|---|---|---|---|---|---|
| `SUPABASE_URL` | `src/config/env.py`, `src/dalton/settings.py` | Everflow 团队登录使用的 Supabase 项目根地址 | `src/config/env.py`, `src/dalton/auth/` | 启动一次 | 重建 `backend` 容器 | 否（核心版默认使用 `local` 本地认证） |
| `SUPABASE_PUBLISHABLE_KEY` | `src/dalton/settings.py` | Supabase 客户端公开匿名密钥 | `src/dalton/settings.py`, `src/dalton/invites.py` | 启动 / 请求读取 | 重建 `backend` 容器 | 否 |
| `SUPABASE_SECRET_KEY` | `src/dalton/settings.py` | Supabase 服务端管理私钥（创建受邀账号等使用） | `src/dalton/settings.py`, `src/dalton/invites.py` | 每次调用管理接口时读取 | 重建 `backend` 容器 | 否 |
| `DALTON_MARKET_DIGEST_OWNER_ID` | `src/dalton/settings.py` | 内部每日市场晨报任务归属用户 ID | `src/dalton/settings.py` | 任务执行时读取 | 重建 `backend` 容器 | 否 |
| `DALTON_AI_FINANCE_OWNER_USER_ID` | `src/dalton/settings.py` | 内部 AI 金融专题跟踪任务归属用户 ID | `src/dalton/settings.py` | 任务执行时读取 | 重建 `backend` 容器 | 否 |
| `DALTON_TRACKING_CARD_CHAT_ID` | `plugins/dalton_data/data_jobs/manifest.yaml`（`automation_skip_chat_env`） | 追踪卡片飞书群 ID（填写裸 `oc_...` 或 `feishu:chat:<id>`；同时兼容旧名 `DALTON_EVE_TRACKING_CHAT_ID`）；发往这个群的自动化完成通知会跳过 | `src/dalton/data_jobs/manifest.py` | 任务投递时读取 | 重建 `backend` 容器 | 否 |
| `DALTON_XAI_OAUTH_CLIENT_ID` | `src/dalton/llm/providers/xai_grok/oauth.py` | 内部原生订阅模型 xAI OAuth 客户端 ID | `src/dalton/llm/providers/xai_grok/oauth.py` | 发起内部订阅授权时 | 重建 `backend` 容器 | 否 |
| `DALTON_CODEX_CLIENT_VERSION` | `src/dalton/settings.py` | 内部 Codex 订阅通道协议客户端版本号 | `src/dalton/settings.py` | 构造请求头时读取 | 重建 `backend` 容器 | 否 |
| `DALTON_XAI_GROK_CLIENT_VERSION` | `src/dalton/settings.py` | 内部 Grok 订阅通道协议客户端版本号 | `src/dalton/settings.py` | 构造请求头时读取 | 重建 `backend` 容器 | 否 |
| `ALPHAENGINE_MCP_URL` | `scripts/dalton/launchd/` | 宿主机 AlphaEngine 桌面自动化桥接地址 | `scripts/dalton/research_runtime/`, `researchdata_bridge.py` | 宿主机守护进程启动读取 | `launchctl kickstart -k` 重启守护进程 | 否 |
| `ALPHAENGINE_MCP_HOST` | `scripts/dalton/launchd/` | 宿主机 AlphaEngine MCP 监听地址 | `scripts/dalton/research_runtime/alphaengine-mcp/` | 守护进程启动一次 | 重启宿主机守护进程 | 否 |
| `ALPHAENGINE_MCP_PORT` | `scripts/dalton/launchd/`, `researchdata_bridge.py` | 宿主机 AlphaEngine MCP 监听端口 | `alphaengine-mcp`, `researchdata_bridge.py` | 守护进程启动一次 | 重启宿主机守护进程 | 否 |
| `GUIDEPOINT_CLIENT_ID` | `scripts/dalton/research_runtime/` | Guidepoint 机构接口 OAuth 客户端 ID | `guidepoint_mcp_oauth.py` | 宿主机代理启动/刷新令牌时 | 重启宿主机 Guidepoint 代理 | 否 |
| `GUIDEPOINT_CLIENT_SECRET` | `scripts/dalton/research_runtime/` | Guidepoint 机构接口 OAuth 客户端密钥 | `guidepoint_mcp_oauth.py` | 同上 | 重启宿主机 Guidepoint 代理 | 否 |
| `GUIDEPOINT_PROXY_PORT` | `scripts/dalton/launchd/` | 宿主机 Guidepoint 代理服务监听端口 | `guidepoint_mcp_proxy.py` | 守护进程启动一次 | 重启宿主机 Guidepoint 代理 | 否 |
| `GUIDEPOINT_ENV_FILE` | `scripts/dalton/launchd/` | 宿主机 Guidepoint 凭据环境文件路径 | `guidepoint_mcp_oauth.py` | 守护进程启动一次 | 重启宿主机 Guidepoint 代理 | 否 |
| `GUIDEPOINT_TOKENS_FILE` | `scripts/dalton/launchd/` | 宿主机 Guidepoint 刷新令牌持久化文件路径 | `guidepoint_mcp_oauth.py` | 每次读写令牌时 | 重启宿主机 Guidepoint 代理 | 否 |
| `SEED_ASR_APP_ID` | `scripts/dalton/seed_asr_client.py` | Everflow 火山引擎豆包语音识别 Seed-ASR 应用 ID | `scripts/dalton/seed_asr_client.py`, `transcription_service` | 转写工作器调用时 | 重启宿主机桥接/转写守护进程或重建 `transcription` 容器 | 否（核心版使用通用 Whisper 接口） |
| `SEED_ASR_ACCESS_KEY` | `scripts/dalton/seed_asr_client.py` | 火山引擎 Seed-ASR 访问令牌 | `scripts/dalton/seed_asr_client.py`, `transcription_service` | 同上 | 同上 | 否 |
| `VOLC_TOS_AK` | `scripts/dalton/seed_asr_client.py` | 火山引擎对象存储 TOS（支撑 Seed-ASR 音频中转）Access Key | `scripts/dalton/seed_asr_client.py` | 同上 | 同上 | 否 |
| `VOLC_TOS_SK` | `scripts/dalton/seed_asr_client.py` | 火山引擎对象存储 TOS Secret Key | `scripts/dalton/seed_asr_client.py` | 同上 | 同上 | 否 |
| `VOLC_TOS_BUCKET` | `scripts/dalton/seed_asr_client.py` | 火山引擎对象存储桶名称 | `scripts/dalton/seed_asr_client.py` | 同上 | 同上 | 否 |
| `VOLC_TOS_ENDPOINT` | `src/dalton/transcription_service/worker_registry.py` | 火山引擎对象存储服务端点 | `worker_registry.py`, `seed_asr_client.py` | 同上 | 同上 | 否 |
| `VOLC_TOS_REGION` | `scripts/dalton/data_assets/` | 火山引擎对象存储地域标识 | `scripts/dalton/data_assets/` | 脚本运行时 | 下次运行生效 | 否 |
| `DALTON_GCAL_CALENDAR_ID` | `scripts/dalton/researchdata_bridge.py:12033` | Everflow 旧版宿主机 `gws` 命令行读取的固定日历 ID（将被个人日历 OAuth 连接器替代） | `scripts/dalton/researchdata_bridge.py` | 桥接脚本调用时 | 重启宿主机桥接进程 | 否 |
| `DALTON_GWS_BIN` | `scripts/dalton/researchdata_bridge.py:1238` | Everflow 宿主机 `gws`（Google Workspace CLI）可执行文件路径 | `scripts/dalton/researchdata_bridge.py` | 桥接进程启动一次 | 重启宿主机桥接进程 | 否 |

#### C3. Everflow Mac 宿主机 `launchd` 守护进程、健康巡检与异地灾备脚本（16 项）

| 变量名 | 来源 | 用途 | 谁读取 | 读取时机 | 改动后生效方式 | 核心安装是否需要 |
|---|---|---|---|---|---|---|
| `DALTON_HOST_VAR_DIR` | `src/dalton/settings.py`, `docker-compose.dalton.yml` | Everflow 宿主机运行时状态目录（挂载进容器供读取巡检状态） | `src/dalton/settings.py`, `docker-compose.dalton.yml` | 容器启动挂载 + 运行期读取 | 重建 `backend` 容器 | 否 |
| `DALTON_BACKEND_VAR_DIR` | `src/dalton/settings.py`, `system_jobs.py` | 容器内映射的宿主机 `var/dalton` 目录路径 | `src/dalton/autonomy/system_jobs.py` | 每次读取运维状态时 | 重建 `backend` 容器 | 否 |
| `DALTON_HOST_SRC_DIR` | `src/dalton/data_jobs/container_runner.py` | 容器化数据任务挂载的宿主机源码目录 | `container_runner.py` | 触发数据任务时 | 重建 `backend` 容器 | 否 |
| `DALTON_HOST_SCRIPTS_DIR` | `src/dalton/data_jobs/container_runner.py` | 容器化数据任务挂载的宿主机脚本目录 | `container_runner.py` | 触发数据任务时 | 重建 `backend` 容器 | 否 |
| `DALTON_OPS_JOBS_VIA_BRIDGE` | `src/dalton/autonomy/system_jobs.py` | 是否通过宿主机研究桥查询 `launchd` 运维任务健康状态 | `src/dalton/autonomy/system_jobs.py` | 每次请求系统任务页时 | 重建 `backend` 容器 | 否 |
| `DALTON_OPS_STATUS_FILE` | `src/dalton/autonomy/system_jobs.py` | 宿主机 `export_ops_status.py` 导出的状态快照 JSON 路径 | `src/dalton/autonomy/system_jobs.py` | 每次请求系统任务页时 | 重建 `backend` 容器 | 否 |
| `DALTON_OPS_STATUS_MAX_AGE_SECONDS` | `src/dalton/autonomy/system_jobs.py` | 宿主机运维状态快照判定陈旧的最大秒数 | `src/dalton/autonomy/system_jobs.py` | 每次检查时 | 重建 `backend` 容器 | 否 |
| `DALTON_OPS_ALERTS_FILE` | `channel-gateway`, `scripts/dalton/ops/_common.sh` | 宿主机看门狗与备份告警队列文件路径 | `channel-gateway`, `scripts/dalton/ops/` | 守护进程轮询时 | 重启宿主机渠道网关进程或脚本下次运行 | 否 |
| `DALTON_OPS_ALERTS_URL` | `scripts/dalton/ops/prod/watchdog.sh` | 宿主机看门狗推送告警至渠道网关的本地回调地址 | `scripts/dalton/ops/prod/watchdog.sh` | 看门狗每次巡检时 | 下次巡检生效 | 否 |
| `DALTON_BRIDGE_ENV_FILE` | `src/dalton/transcription_service/preflight.py` | 宿主机研究桥专用环境文件路径（默认 `~/.config/dalton/bridge.env`） | `install_bridge.sh`, `preflight.py` | 桥接安装与启动时 | 重启宿主机桥接进程 | 否 |
| `DALTON_TRANSCRIPTION_ENV_FILE` | `src/dalton/transcription_service/__main__.py` | 宿主机独立转写守护进程环境文件路径 | `transcription_service/__main__.py` | 进程启动一次 | 重启宿主机转写守护进程 | 否 |
| `DALTON_PROD_ENV_FILE` | `scripts/dalton/ops/dalton_data_backup.sh` | Everflow 生产备份脚本读取的仓库 `.env` 路径 | `scripts/dalton/ops/dalton_data_backup.sh` | 备份脚本每次执行时 | 下次备份生效 | 否（核心版用 `scripts/standalone/backup.sh`） |
| `DALTON_OFFSITE_BACKUP_ENV_FILE` | `scripts/dalton/ops/_common.sh` | Everflow 异地备份凭据环境文件路径 | `scripts/dalton/ops/` | 备份脚本每次执行时 | 下次备份生效 | 否 |
| `DALTON_BACKUP_KEY_FILE` | `scripts/dalton/ops/_common.sh` | Everflow 生产备份加密密钥文件路径 | `scripts/dalton/ops/` | 备份脚本每次执行时 | 下次备份生效 | 否 |
| `DALTON_RCLONE_REMOTE` | `scripts/dalton/ops/dalton_data_backup.sh` | Everflow 异地网盘同步 `rclone` 远端名称 | `dalton_data_backup.sh`, `dalton_db_offsite.sh` | 备份脚本每次执行时 | 下次备份生效 | 否 |
| `DALTON_RCLONE_DRIVE_DIR` | `scripts/dalton/ops/dalton_data_backup.sh` | Everflow 异地网盘备份目标目录路径 | `dalton_data_backup.sh`, `dalton_db_offsite.sh` | 备份脚本每次执行时 | 下次备份生效 | 否 |

#### C4. 上游 Ginlix 多租户云平台专属变量（`HOST_MODE=platform`，15 项）

| 变量名 | 来源 | 用途 | 谁读取 | 读取时机 | 改动后生效方式 | 核心安装是否需要 |
|---|---|---|---|---|---|---|
| `PLATFORM_SERVICE_URL` | `src/config/env.py` | 上游云平台独立账号计费微服务地址（原 `AUTH_SERVICE_URL`） | `src/config/env.py` | 启动一次 | 重建 `backend` 容器 | 否（Dalton 固定 `HOST_MODE=oss`） |
| `LANGALPHA_DATA_URL` | `src/config/env.py`, `plugins/langalpha_market_data/mcp.json` | 上游托管行情聚合网关 HTTP 地址（原 `GINLIX_DATA_URL`） | `src/config/env.py`, `langalpha_market_data` | 启动一次 | 重建 `backend` 容器 | 否 |
| `LANGALPHA_DATA_WS_URL` | `src/config/env.py` | 上游托管行情实时推送 WebSocket 地址（原 `GINLIX_DATA_WS_URL`） | `src/config/env.py` | 启动一次 | 重建 `backend` 容器 | 否 |
| `LANGALPHA_DATA_SEC_ENABLED` | `src/config/env.py` | 是否经上游托管行情网关转发 SEC 披露查询（原 `GINLIX_DATA_SEC_ENABLED`） | `src/config/env.py` | 启动一次 | 重建 `backend` 容器 | 否（Dalton 使用开源 `dalton_sec`） |
| `LANGALPHA_DATA_SANDBOX_URL` | `src/config/env.py` | 远端沙箱访问上游托管行情服务的公开地址（原 `PUBLIC_API_BASE_URL`，未设时回退 `LANGALPHA_DATA_URL`） | `src/config/env.py`, `src/ptc_agent/core/sandbox/` | 启动一次 | 重建 `backend` 容器 | 否 |
| `FIRECRAWL_PARTNER_BASE_URL` | `.env.example`, `src/config/env.py` | 上游云平台自动为租户开通子账号的 Firecrawl 合作伙伴接口地址 | `src/config/env.py` | 启动一次 | 重建 `backend` 容器 | 否 |
| `FIRECRAWL_PLATFORM_KEY` | `.env.example`, `src/config/env.py` | 上游云平台 Firecrawl 合作伙伴主密钥 | `src/config/env.py` | 启动一次 | 重建 `backend` 容器 | 否 |
| `FIRECRAWL_ACCOUNT_EMAIL_DOMAIN` | `.env.example`, `src/config/env.py` | 上游云平台自动派生抓取子账号的邮箱域名 | `src/config/env.py` | 启动一次 | 重建 `backend` 容器 | 否 |
| `OAUTH_RESOURCE_ISSUER` | `.env.example`, `src/config/env.py` | 外部 OAuth 资源服务器令牌签发方标识 | `src/config/env.py`, `src/server/auth/oauth_resource.py` | 启动一次 | 重建 `backend` 容器 | 否 |
| `OAUTH_RESOURCE_JWKS_URL` | `.env.example`, `src/config/env.py` | 外部 OAuth 资源服务器 JWKS（JSON 网络公钥集合）验签地址 | `src/config/env.py`, `src/server/auth/oauth_resource.py` | 启动一次 | 重建 `backend` 容器 | 否 |
| `OAUTH_RESOURCE_AUDIENCE` | `.env.example`, `src/config/env.py` | 外部 OAuth 资源服务器受众声明（Audience） | `src/config/env.py`, `src/server/auth/oauth_resource.py` | 启动一次 | 重建 `backend` 容器 | 否 |
| `OAUTH_CLI_CLIENT_ID` | `.env.example`, `src/config/env.py` | `la login` 命令行授权流使用的公开客户端 ID | `src/config/env.py` | 启动一次 | 重建 `backend` 容器 | 否 |
| `MCP_CLIENT_METADATA_URL` | `src/config/env.py` | 远程 MCP OAuth 动态客户端元数据文档 URL | `src/config/env.py` | 启动一次 | 重建 `backend` 容器 | 否 |
| `ORG_CONNECTOR_CREDENTIAL_TOKEN` | `.env.example` | 上游云平台组织级连接器跨服务凭据交换令牌 | `src/server/` | 启动一次 | 重建 `backend` 容器 | 否 |
| `USD_TO_CREDITS_RATE` | `src/config/env.py` | 上游云平台美元兑积分点数换算汇率 | `src/config/env.py` | 启动一次 | 重建 `backend` 容器 | 否 |

---

### 1.5 D 类：前端构建期变量（`VITE_*` 及构建插件变量，共 27 项）

> **治理准则**：Vite 在执行 `pnpm build` 时会将 `import.meta.env.VITE_*` 静态内联进浏览器产物并运行构建插件。按下表拆分为：**D1 保留在构建期确定（12 项，含 Vite 构建插件读取的符号表上传与编译器开关）**、**D2 改为运行期从后端读取（12 项，第 4 批落地，登录前公开参数走 `GET /api/v1/dalton/public-config`，登录后形态与能力统一走 `useCapabilities()`，`import.meta.env.VITE_*` 保留为离线兜底）**、**D3 历史遗留与上游平台专属（3 项）**。

#### D1. 保留在构建期确定的变量（12 项）

| 变量名 | 来源 | 用途 | 谁读取 | 读取时机 | 改动后生效方式 | 核心安装是否需要 |
|---|---|---|---|---|---|---|
| `VITE_HOST_MODE` | `web/src/config/hostMode.ts`, `Dockerfile.web`, `Dockerfile.edge` | 区分开源自托管构建（`oss`）与上游多租户云平台构建（`platform`），参与路由根路径与静态代码裁剪 | `web/src/config/hostMode.ts`, `web/vite.config.js` | 前端构建期（静态常量） | 重新构建前端产物 / `edge` 镜像（Dalton 全形态固定 `oss`） | 是（`Dockerfile.edge` 固定写入 `oss`） |
| `VITE_API_BASE_URL` | `web/src/api/client.ts`, `AuthContext.tsx`, `vite.config.js` | 前端请求后端的基准根地址（首屏首个请求前确定，并参与生成内嵌框架安全头） | `web/src/api/client.ts`, `localAuth.ts`, `web/vite.config.js:framePolicy` | 前端构建期 | 重新构建前端镜像（核心安装经 Caddy 同源反代固定为空串 `""`，适配任意域名） | 是（`Dockerfile.edge` 固定为空 `""`） |
| `VITE_DALTON_UI` | `.env.core.example`, `web/src/config/brand.ts`, `Dockerfile.edge` | 开启 Dalton 界面特性与定制设置面板的静态构建开关 | `web/src/config/brand.ts:isDaltonBuild` | 前端构建期 | 重新构建前端镜像（Dalton 发行镜像固定为 `true`） | 是（固定 `true`） |
| `VITE_CDN_BASE` | `web/vite.config.js:63`, `staleBuild.tsx` | Vite 打包静态资源公共基础路径（`base` 配置，重写所有资源分块引用路径） | `web/vite.config.js`, `web/src/lib/staleBuild.tsx` | 前端构建期 | 重新构建前端镜像 | 否（同源部署固定 `/`） |
| `VITE_SENTRY_DSN` | `web/src/lib/sentry.ts`, `sentrySourcemaps.ts` | 前端异常采集地址，并在构建期触发插件向产物写入调试标识 | `web/src/lib/sentry.ts`, `web/scripts/vite-plugins/sentrySourcemaps.ts` | 前端构建期 + 浏览器首屏后加载 | 重新构建前端镜像 | 否 |
| `VITE_SENTRY_ENVIRONMENT` | `web/src/lib/sentry.ts` | 与构建期符号表配套的前端 Sentry 环境标识 | `web/src/lib/sentry.ts` | 前端构建期 | 重新构建前端镜像 | 否 |
| `SENTRY_AUTH_TOKEN` | `web/scripts/vite-plugins/sentrySourcemaps.ts:24` | 前端构建期将隐藏生成的 Source Maps（源码映射符号表）上传至 Sentry 后立即删除的构建机令牌（仅构建插件读取，保持在浏览器产物之外） | `web/scripts/vite-plugins/sentrySourcemaps.ts` | 前端 `pnpm build` 构建期 | 重新执行前端构建（须同时提供 `SENTRY_ORG` 与 `SENTRY_PROJECT`） | 否（仅开启前端符号表上传时配置） |
| `SENTRY_PROJECT` | `web/scripts/vite-plugins/sentrySourcemaps.ts:26` | 前端 Source Maps 上传目标 Sentry 项目短名（配合 B4 的 `SENTRY_ORG` 使用） | `web/scripts/vite-plugins/sentrySourcemaps.ts` | 前端 `pnpm build` 构建期 | 重新执行前端构建 | 否 |
| `REACT_COMPILER` | `web/scripts/react-plugins.ts:10` | 控制 Vite 构建是否启用 React Compiler（React 自动记忆化编译插件，默认开启，传 `off` 切回标准编译） | `web/scripts/react-plugins.ts` | 前端构建期 / 开发服务器启动期 | 重新构建前端或重启 `pnpm dev` | 否（使用默认开启） |
| `VITE_PROXY_BACKEND` | `web/vite.config.js:49` | 本地执行 `pnpm dev` 时 Vite 开发服务器转发 `/api` 的后端地址 | `web/vite.config.js` | 仅本地开发服务器启动期 | 重启本地 `pnpm dev` | 否（仅开发期） |
| `VITE_HMR_CLIENT_PORT` | `web/vite.config.js:52` | 本地经反向代理开发时浏览器连接 HMR（热模块替换）的端口 | `web/vite.config.js` | 仅本地开发服务器启动期 | 重启本地 `pnpm dev` | 否（仅开发期） |
| `VITE_DEV_ALLOWED_HOSTS` | `web/vite.config.js:57` | 本地开发服务器允许访问的自定义主机名列表 | `web/vite.config.js` | 仅本地开发服务器启动期 | 重启本地 `pnpm dev` | 否（仅开发期） |

#### D2. 改为运行期从后端读取的变量（12 项）

| 变量名 | 来源 | 用途 | 谁读取 | 读取时机 | 改动后生效方式（现行 → 改造后） | 核心安装是否需要 |
|---|---|---|---|---|---|---|
| `VITE_DALTON_AUTH` | `.env.core.example`, `web/src/config/daltonAuth.ts`, `Dockerfile.edge` | 前端登录流分支选择（`local` / `supabase` / 空值免密） | `web/src/config/daltonAuth.ts` | 现行构建期 → **第 4 批改为应用挂载前从 `public-config` 读取 `auth_mode`（网络异常时回退构建期值）** | 现行需重建镜像 → **改造后单份预构建 `edge` 镜像通用于 `local`、`supabase` 与 `oss` 试用模式** | 是（改造后免重建切换） |
| `VITE_DALTON_PROFILE` | `web/src/config/brand.ts`, `daltonSetup.ts`, `Dockerfile.edge` | 前端安装形态首屏兜底标识（`core` / `everflow`） | `web/src/config/brand.ts`, `daltonSetup.ts`, `useCapabilities.ts` | 现行构建期首屏兜底 + 登录后读取 `/api/v1/dalton/capabilities` | **登录前由 `public-config.profile` 提供首屏形态，登录后与 `useCapabilities().profile` 对齐（均源于后端 `src.dalton.profile`）** | 是（由后端 `src.dalton.profile` 权威下发） |
| `VITE_BRAND_NAME` | `.env.core.example`, `web/.env.dalton`, `web/src/config/brand.ts` | 网页标题栏、登录页与侧栏显示的品牌名称 | `web/src/config/brand.ts`, `web/src/main.tsx`, `web/src/i18n.ts` | 现行构建期 + `useCapabilities()` 部分覆盖 | **登录前由 `public-config.brand_name` 下发、登录后随 `useCapabilities().brandName` 即时同步 SPA 标题与 `{brand}` 插值** | 选填（默认 `Dalton`） |
| `VITE_BRAND_MARK` | `.env.core.example`, `web/.env.dalton`, `web/index.html`, `BrandMark.tsx` | 品牌图标样式选择（`langalpha` 中性图标或 `everflow` 专属图标） | `web/src/config/brand.ts`, `web/index.html`, `BrandMark.tsx` | 现行构建期 | **改为随 `public-config.brand_mark`（按 `src.dalton.profile` 推导）动态切换图标与 `link[rel=icon]`** | 选填（核心版默认中性图标） |
| `VITE_DALTON_INVITE_EMAIL_DOMAIN` | `web/src/config/daltonAuth.ts`, `Dockerfile.edge` | 登录框输入纯用户名时自动拼接的内部邮箱后缀（与后端 `DALTON_INVITE_EMAIL_DOMAIN` 保持一致） | `web/src/config/daltonAuth.ts` | 现行构建期固化 | **改为从 `public-config.invite_email_domain` 动态读取后端生效值**，管理员网页修改后前后端同步生效 | 选填（默认 `team.dalton.local`） |
| `VITE_SUPABASE_URL` | `web/src/lib/supabase.ts`, `Dockerfile.web`, `vite.config.js` | `supabase` 认证模式下浏览器初始化认证 SDK 的项目地址 | `web/src/lib/supabase.ts`, `localUser.ts` | 现行构建期 | **当 `auth_mode === 'supabase'` 时由 `public-config` 下发并在挂载前初始化 Supabase 客户端** | 否 |
| `VITE_SUPABASE_PUBLISHABLE_KEY` | `web/src/lib/supabase.ts`, `Dockerfile.web` | `supabase` 认证模式下浏览器使用的公开匿名密钥 | `web/src/lib/supabase.ts`, `localUser.ts` | 现行构建期 | **同上，随 `public-config` 下发** | 否 |
| `VITE_AUTH_USER_ID` | `web/src/config/localUser.ts` | `oss` 免密试用模式下前端展示的默认用户 ID | `web/src/config/localUser.ts` | 现行构建期 | **当 `auth_mode === 'oss'` 时由 `public-config.auth_user_id` 返回** | 否 |
| `VITE_COOKIE_DOMAIN` | `web/src/lib/locale.ts`, `web/src/lib/supabase.ts` | 跨子域部署时语言偏好与会话 Cookie 的父域名属性 | `web/src/lib/locale.ts`, `supabase.ts` | 现行构建期 | **由后端读取 `.env` 经 `public-config.cookie_domain` 可选透传，默认保持当前主机作用域** | 否 |
| `VITE_CONTACT_EMAILS` | `web/src/config/supportLinks.ts:32` | 帮助菜单展示的技术支持联系邮箱列表 | `web/src/config/supportLinks.ts` | 现行构建期 | **由后端读取 `.env` 经 `public-config.contact_emails` 透传（网页表单编辑留待 §9 排期）** | 选填 |
| `VITE_PRIVACY_URL` | `web/src/config/supportLinks.ts:55`, `PersonalIntegrationsCard.tsx:303` | 登录页、个人连接卡片与帮助菜单展示的隐私政策外部链接 | `supportLinks.ts`, `PersonalIntegrationsCard.tsx` | 现行构建期 | **由后端读取 `.env` 经 `public-config.privacy_url` 透传（网页表单编辑留待 §9 排期）** | 选填 |
| `VITE_SUPPORT_CONTACT_ENABLED` | `web/src/config/supportLinks.ts:52` | 上游多租户 `platform` 模式下控制台在线支持入口开关 | `web/src/config/supportLinks.ts` | 前端构建期（调用 `consoleUrl()`，在 Dalton 固定 `HOST_MODE=oss` 下恒为 `null`） | **确认为上游 `platform` 模式专属空操作，保持原状归档** | 否 |

#### D3. 历史遗留与上游平台专属构建期变量（3 项）

| 变量名 | 来源 | 用途 | 谁读取 | 读取时机 | 改动后生效方式与收敛建议 | 核心安装是否需要 |
|---|---|---|---|---|---|---|
| `VITE_DALTON_MODE` | `web/src/components/Main/Main.tsx:81,189,196`, `useNavItems.ts:14`, `creditPauseCard.ts:29` | 早期遗留的导航开关：设了就隐藏行情和仪表盘。Everflow 生产从未设置，两者一直显示（12-06 修正：行情改看能力 `market_enabled`，仪表盘始终显示，跳转回到 `/dashboard`） | `Main.tsx`, `useNavItems.ts`, `creditPauseCard.ts` | 前端构建期 | 第 4 批步骤 4d 将这 3 个文件的引用统一替换为 `isDaltonBuild`（`web/src/config/brand.ts:41`）后退役该变量 | 否（代码内部清理） |
| `VITE_APP_ENTRY_PATH` | `web/src/config/hostMode.ts` | 上游 `VITE_HOST_MODE=platform` 模式下 SPA（单页网页应用）挂载子路径（默认 `/app`） | `web/src/config/hostMode.ts` | 前端构建期 | 仅上游多租户平台使用，保持构建期不变 | 否 |
| `VITE_PLATFORM_URL` | `web/src/config/supportLinks.ts`, `Dockerfile.web` | 上游 `platform` 模式下跳转账户与账单门户根路径（默认 `/account`） | `supportLinks.ts`, `Automations/utils/status.ts`, `ChatAgent/` | 前端构建期 | 仅上游多租户平台使用，保持构建期不变 | 否 |

---

### 1.6 附录：内部状态标记、子进程上下文注入与测试专用变量说明（免运维配置）

代码扫描中还存在以下由程序自身维护或专供自动化测试使用的变量，它们属于内部运行时契约，单列备案备查：

1. **数据库内部状态标记**：`SETUP_COMPLETED`（`src/server/services/setup_settings/catalog.py:16`，仅作为 `deployment_settings` 表内的向导完成标记行，保持在 `os.environ` 导出范围之外）。
2. **沙箱、MCP 与宿主机桥接内部子进程传递字段**：`LANGALPHA_HELPER_DIR`（sync16 上游 #915：桌面应用浏览器宿主传给命令的共享目录，Dalton 不发桌面应用）、`PTC_WORKSPACE_CONFIG`、`PTC_ALLOWED_SERVERS`、`LANGALPHA_WORKSPACE_CONFIG`、`LANGALPHA_ALLOWED_SERVERS`、`PTC_CONFIG_FILE`、`LANGALPHA_CONFIG_FILE`（sync17 上游把 `PTC_CONFIG_FILE` 改名为它，旧名设置时后端拒绝启动）、`MCP_SUPERVISOR`、`MCP_SUPERVISOR_ROOT`、`MCP_SUPERVISOR_IDLE_S`、`MCP_TRACE_FILE`、`GINLIX_TOKEN_FILE`、`LANGALPHA_DATA_TOKEN_FILE`（sync19 上游 #973：沙箱里行情客户端读取的令牌文件路径，由宿主注入）、`FUSE_LIBRARY_NAME`、`FUSE_LIBRARY_PATH`、`MFUSEPY_CHECK_OVERRIDES`、`AGENT_BROWSER_USER_AGENT`、`AGENT_BROWSER_JSON`、`AGENT_BROWSER_PROXY_BYPASS`、`CHARTKIT_RENDER_DIR`、`LANGALPHA_LOCAL_COMPUTER`、`LANGALPHA_OWNER_SECRET`、`LANGALPHA_DESKTOP_APP`、`LANGALPHA_RELOAD`、`LANGALPHA_STDIO_OWN_PYTHON`、`LANGALPHA_DATA_HOSTED_ACCESS`、`GOOGLE_GENAI_HTTP_CLIENT`、`DALTON_BACKUP_PG_DSN`（宿主机向 `compose-backup` 容器内部交接专用 DSN 覆写）；以及宿主机 `researchdata_bridge` 与定时数据脚本在拉起子任务时内部注入的路径/上下文变量（`DALTON_RUN_ID`、`DALTON_RUN_DIR`、`DALTON_OUTBOX_FILE`、`DALTON_SECRETS_DIR`、`DALTON_OCW_*`、`DALTON_RESEARCH_*`、`DALTON_WIKI_*`、`DALTON_MARKET_DIGEST_*`、桥接脚本内兼容别名 `FEISHU_APP_ID` / `FEISHU_APP_SECRET`）。
3. **沙箱镜像配方构建常量与本机多工作树调试路径**：`Dockerfile.sandbox` 内部构建版本锁（`NODE_VERSION`、`PLAYWRIGHT_VERSION`、`AGENT_BROWSER_VERSION`、`AGENT_BROWSER_SHA256_*`、`SANDBOX_CPUS`）及本机并行调试 `.env` 路径钩子（`DALTON_DOTENV_PATH`、`DALTON_REPO_ENV_FILE`）。
4. **测试与 CI（持续集成）专用超时及故障注入钩子**：`PYTEST_CURRENT_TEST`、`CODE_RUN_SLOT_TTL`、`CODE_RUN_QUEUE_TIMEOUT`、`BURST_COUNTER_TTL`、`WSFILES_TEST_PAUSE_*`、`DALTON_ASR_FAKE_*`、`DALTON_BRIDGE_TEST_*`、`FAKE_LLM_*`、`E2E_*`、`PERF_*`、`KTP_*`——仅在 `pytest` 或 Playwright 测试夹具中注入。
5. **改名前的旧配置名（启动期严格冲突校验）**：`EGRESS_RELAY_BASE_URL`（现名 `SERVER_SANDBOX_URL`，见 §1 表）。后端启动时把旧名的值当作新名使用并记录弃用警告，新旧两名同时设置且值不同时拒绝启动；`scripts/standalone/init.sh` 先尝试改名迁移，迁移跳过而旧名仍有值时，不写入新名的默认值。
6. **改名前的旧配置名（运行期软回退）**：`DALTON_EVE_TRACKING_CHAT_ID`（现名 `DALTON_TRACKING_CARD_CHAT_ID`，见 §1.4 C2 表）。两个名字都写在任务清单的 `automation_skip_chat_env` 里：新名未设置时读旧名，两者都设置时以新名为准。
7. **第三方模型 SDK 默认回退键**：`ZAI_API_BASE`（`src/llms/vendor/langchain_zai/chat_models.py:185`，智谱适配层 SDK 字段缺省回退键，运行期基础地址由模型目录显式传入）。
8. **上游 sync17（#934）新增产品链接与首页路径构建期变量（Dalton 构建不读取或由自有逻辑接管）**：`VITE_DOCS_URL`、`VITE_DOWNLOAD_URL`（`web/src/config/supportLinks.ts`，`isDaltonBuild` 下固定走自托管 `/help` 且无桌面下载页）、`VITE_OPENING`（`web/src/lib/appRoutes.ts`，多 pack 产品首页路由覆写，Dalton 保持默认路由）。
9. **补充休市表路径覆写**：`DALTON_MONITOR_HOLIDAYS_PATH`（`src/dalton/market_calendar.py`，默认读仓库内 `scripts/dalton/monitor_feeds/market_holidays.json`，生产与核心安装都不设，供本机调试指向别的表）。

---

### 1.7 脚本覆写变量与 D6 合入增量变量归档账本（第 4 批步骤 4b 对账，共 271 项）

针对 §7 复核项 2 与静态对账单测 `tests/unit/dalton/test_deployment_credentials_env_inventory.py` 中的待复核集合，本节完成全仓 `scripts/standalone/*.sh`、`scripts/standalone/*.py`、`scripts/dalton/ops/**/*.sh`、`scripts/dalton/ops/prod/export_ops_status.py`、`src/` 增量代码、渠道网关 `integrations/dalton-channel-gateway/src/` 及插件 `mcp.json` 的逐项清点归档（本节独立列于 §1.6 之后，使基线表 §1.2–§1.5 的 463 项与单测保持一致，静态单测正式计数为 271 项〔§1.7.2 208 项 + §1.7.3 63 项〕，全仓合计 734 项）。

#### 1.7.1 §7 复核项 2 点名脚本变量定类明细

| 变量名 | 所在脚本与行号 | 默认值与用途 | 归档分类 | 治理边界 |
|---|---|---|---|---|
| `DALTON_MIGRATE_DRAIN_TIMEOUT_S` | `scripts/standalone/upgrade.sh:1073` | 默认 `30`（秒）；升级停服后等待 PostgreSQL 活跃会话连接排空的总时限 | **A6**（镜像构建、运行调优与故障诊断） | 仅升级命令执行期由宿主机终端传入，保留在运维环境 |
| `DALTON_GATEWAY_WAIT_TIMEOUT` | `scripts/dalton/ops/prod/deploy_main.sh:35` | 默认 `60`（秒）；Everflow 生产发布脚本切换渠道网关后等待 `/health` 就绪时限 | **C3**（Mac 宿主机守护与灾备脚本） | 仅 Everflow 宿主机发布脚本读取，核心安装隐去 |
| `DALTON_PG_BACKUP_DIR` | `scripts/dalton/ops/prod/db_offsite.sh:67`、`offsite-backup.env.example:66` | 默认 `${BACKUP_ROOT}/pg`；Everflow 异地灾备外置磁盘的 PostgreSQL 转储目录 | **C3**（Mac 宿主机守护与灾备脚本） | 仅宿主机异地备份脚本读取，核心安装隐去 |

#### 1.7.2 全仓 Shell 脚本参数覆写变量完整归档（共 210 项：A6 29 项 + C3 181 项）

1. **独立核心安装维护脚本调优覆写项（`scripts/standalone/*.sh`、`scripts/standalone/*.py`，共 29 项 → 归入 A6）**：
   - 升级排空与健康探测（`upgrade.sh`，同时被生产 `deploy_main.sh` 共用）：`DALTON_DRAIN_DEADLINE_MIN`（默认 `15` 分钟，后端排空模式最长等待时限）、`DALTON_DRAIN_POLL_S`（默认 `30` 秒，后端排空状态轮询间隔）、`DALTON_MIGRATE_DRAIN_TIMEOUT_S`、`DALTON_MIGRATE_DRAIN_EXEC_TIMEOUT_S`、`DALTON_ALEMBIC_QUERY_TIMEOUT_S`、`DALTON_POST_UPGRADE_HEALTH_RETRIES`、`DALTON_POST_UPGRADE_HEALTH_SLEEP_S`、`DALTON_RECOVERY_HEALTH_RETRIES`、`DALTON_RECOVERY_HEALTH_SLEEP_S`；
   - 备份恢复与发布锁（`backup.sh`、`restore.sh`、`init.sh`、`pg_incremental_backup.sh`、`pg_incremental_restore.sh`）：`DALTON_BACKUP_LOCK_TIMEOUT_S`、`DALTON_BACKUP_MIRROR_TIMEOUT_S`、`DALTON_BACKUP_PG_DUMP_TIMEOUT_S`、`DALTON_BACKUP_SNAPSHOT_IMPORT_TIMEOUT_S`、`DALTON_PUBLISH_LOCK_FILE`、`DALTON_PUBLISH_LOCK_MISSING_PID_GRACE_S`、`DALTON_PUBLISH_LOCK_WAIT_S`、`DALTON_CHAT_UPLOAD_STORAGE_BUCKET`（桶名兼容回退项）、`DALTON_PG_BASE_BACKUP_DIR`、`DALTON_PG_BASE_MIN_FREE_GB`、`DALTON_PG_BASE_RESTORE_DIR`、`DALTON_PG_BASE_RETAIN_FULLS`、`DALTON_PG_BASE_RETAIN_WEEKS`、`DALTON_PG_BASE_TOOL_MODE`、`DALTON_PG_BIN_DIR`；
   - 迁移前外键一致性校验（`validate_d049_fks.sh`）：`DALTON_ENV_FILE`、`DALTON_FK_VALIDATE_DSN`、`DALTON_FK_VALIDATE_LOCK_TIMEOUT`、`DALTON_PROJECT_NAME`、`DALTON_WORK_DIR`。
2. **Everflow 宿主机生产发布、切换、回滚、看门狗、运维状态导出与异地灾备脚本专属覆写项（`scripts/dalton/ops/**/*.sh`、`scripts/dalton/ops/prod/export_ops_status.py` 与 `scripts/dalton/docker_build_backend.sh`，共 181 项 → 归入 C3）**：
   - 发布、远程构建与网关编排（`prod/deploy_main.sh`、`prod/remote_build.sh`、`prod/wait_backend_idle.sh`、`docker_build_backend.sh`）：`DALTON_ALEMBIC_QUERY_RETRY_DELAY_S`、`DALTON_BACKEND_BUSY_THREADS_SQL`、`DALTON_BACKEND_IMAGE_BUILD_SCRIPT`、`DALTON_BACKEND_IMAGE_BUILD_TIMEOUT`、`DALTON_BACKEND_IMAGE_IMPORT_CHECK_CODE`、`DALTON_BACKEND_IMAGE_IMPORT_CHECK_TIMEOUT`、`DALTON_BACKEND_IMAGE_REPO`、`DALTON_BACKEND_IMAGE_TAG`、`DALTON_BRIDGE_HEALTH_REQUEST_TIMEOUT`、`DALTON_BRIDGE_DRAIN_POLL_INTERVAL`、`DALTON_BRIDGE_DRAIN_TIMEOUT`、`DALTON_BRIDGE_PLIST_FILE`、`DALTON_BRIDGE_POLL_INTERVAL`、`DALTON_BRIDGE_WAIT_TIMEOUT`、`DALTON_CONTAINER_LOG_DIR`、`DALTON_DEPLOY_BACKUP_POLL_S`、`DALTON_DEPLOY_BACKUP_WAIT_S`、`DALTON_DEPLOY_BACKUP_WAIT_STATE_FILE`、`DALTON_DEPLOY_LIB_ONLY`、`DALTON_DEPLOY_LOCK_FILE`、`DALTON_DEPLOY_LOCK_HELD_FD`、`DALTON_DEPLOY_LOCK_OWNER_PID`、`DALTON_DEPLOY_PENDING_IMAGE_FILE`、`DALTON_DEPLOY_REEXECED`、`DALTON_DEPLOY_STATE_FILE`、`DALTON_PENDING_HOST_RESTARTS_FILE`、`DALTON_DEPLOY_VERIFY_LEGACY_DUMP_FILE`、`DALTON_EDGE_COMPOSE_TIMEOUT`、`DALTON_GATEWAY_POLL_INTERVAL`、`DALTON_GATEWAY_PORT`、`DALTON_GATEWAY_WAIT_TIMEOUT`、`DALTON_LOCAL_BUILD`、`DALTON_POSTGRES_CONTAINER`、`DALTON_PYPI_MIRROR`、`DALTON_REMOTE_BUILD_DIR`、`DALTON_REMOTE_BUILD_HOST`、`DALTON_REMOTE_BUILD_KEEP_STAGING`、`DALTON_REMOTE_BUILD_PLATFORM`、`DALTON_REMOTE_BUILD_SCRIPT`、`DALTON_REMOTE_BUILD_TIMEOUT`、`DALTON_REMOTE_BUILD_VITE_WHITELIST`、`DALTON_REMOTE_RSYNC_RETRIES`、`DALTON_REMOTE_SSH_CONNECT_TIMEOUT`、`DALTON_REMOTE_STAGING_DIR`、`DALTON_SELF_TEST_TIMEOUT_S`、`DALTON_WAIT_IDLE_SCRIPT`、`DALTON_BACKEND_HEALTH_WAIT_TRIES`；
   - 宿主机本地与异地备份恢复及运维状态导出（`_common.sh`、`prod/backup.sh`、`prod/pg_incremental_backup.sh`、`prod/export_ops_status.py`、`prod/data_backup.sh`、`prod/db_offsite.sh`、`prod/upload_frozen_backup_set.sh`、`prod/recover_baseline_model.sh`、`prod/generate_minio_inline_fixture.sh`、`dalton_config_git_backup.sh`）：`DALTON_BACKEND_WATCHDOG_PLIST_FILE`、`DALTON_BACKUP_ALERTS_FILE`、`DALTON_BACKUP_COMPOSE_FILES`、`DALTON_BACKUP_DETAIL_LOG`、`DALTON_BACKUP_DIR`、`DALTON_BACKUP_LOAD_ENV`、`DALTON_BACKUP_ROOT`、`DALTON_BACKUP_SCRIPTS_DIR`、`DALTON_BACKUP_SCRIPTS_GLOBS`、`DALTON_BACKUP_SETS_DIR`、`DALTON_BACKUP_SET_MODE`、`DALTON_BACKUP_TAG`、`DALTON_BACKUP_WEEKDAY`、`DALTON_CHANNEL_GATEWAY_URL`、`DALTON_COLIMA_DIR`、`DALTON_CONFIG_BACKUP_REPO_DIR`、`DALTON_CONFIG_COLIMA_EXCLUDES`、`DALTON_CONFIG_MAX_FILE_MB`、`DALTON_CONFIG_PROD_OVERRIDE_PATTERNS`、`DALTON_CONFIG_USER_EXCLUDES`、`DALTON_CONFIG_VAR_EXCLUDES`、`DALTON_DATA_BACKUP_LOAD_PROD_ENV`、`DALTON_DATA_VAR_EXCLUDES`、`DALTON_DB_DRIVE_RETAIN`、`DALTON_DB_OFFSITE_ALLOW_STALE`、`DALTON_DB_OFFSITE_LEGACY_ONLY`、`DALTON_DB_RETAIN_COUNT`、`DALTON_DOCKER_HELPER_IMAGE`、`DALTON_DRIVE_RETAIN_WEEKS`、`DALTON_EXTERNAL_MOUNT_ROOT`、`DALTON_EXTERNAL_TMP_ROOT`、`DALTON_FROZEN_PACK_SPACE_MULTIPLIER`（运维专用，默认 `1.1`，仅在冷冻备份上传工具打包前检查外置盘可用空间时读取）、`DALTON_GIT_PUSH_RETRY_DELAY_SEC`、`DALTON_LATEST_VERIFIED_SET`、`DALTON_LAUNCHAGENTS_DIR`、`DALTON_LAUNCHAGENTS_GLOBS`、`DALTON_MINIO_BUCKET`、`DALTON_MINIO_FIXTURE_PORT`、`DALTON_MINIO_MC_ALIAS`、`DALTON_MINIO_MIRROR_OBJECTS_DIR`、`DALTON_MINIO_VOLUME`、`DALTON_OFFSITE_BACKUP_LOG_FILE`、`DALTON_PG_BACKUP_ACTIVE_ID_FILE`、`DALTON_PG_BACKUP_DIR`、`DALTON_PG_BACKUP_LOG`、`DALTON_PG_BACKUP_LOG_FILE`、`DALTON_PG_BACKUP_NEXT_ID_FILE`、`DALTON_PG_BACKUP_PLIST_FILE`、`DALTON_PG_BACKUP_TAG_FILE`、`DALTON_PG_BASEBACKUP_ALERT_STATE_FILE`、`DALTON_PG_BASEBACKUP_DETAIL_LOG`、`DALTON_PG_BASEBACKUP_LOG`、`DALTON_PG_INCREMENTAL_BACKUP_SCRIPT`、`DALTON_PG_INCREMENTAL_LIB`、`DALTON_PG_BASEBACKUP_PLIST_FILE`、`DALTON_PG_RESTORE_COMPOSE_SERVICE`、`DALTON_PG_RESTORE_DOCKER_IMAGE`、`DALTON_PROD_CHECKOUT_DIR`、`DALTON_PROD_VAR_DIR`、`DALTON_PRUNE_SCRIPT`、`DALTON_RCLONE_BIN`、`DALTON_RCLONE_CACHE_DIR`、`DALTON_RCLONE_LOG_DIR`、`DALTON_REDIS_CONTAINER`、`DALTON_REDIS_DIAG_ALERT_STATE_FILE`、`DALTON_REPO_PYTHON`、`DALTON_REPO_ROOT`、`DALTON_SANDBOX_CONTAINER_PREFIX`、`DALTON_SANDBOX_MAX_SIZE_GB`、`DALTON_USER_CONFIG_DIR`、`DALTON_WATCHDOG_FAILURES_FILE`、`DALTON_WEEKLY_BACKUP_ROOT`、`DALTON_WEEKLY_MINIO_MODE`；
   - 研究宿主、转写与守护服务切换回滚及看门狗（`host_services_switch.sh`、`research_runtime_migrate.sh`、`usage_collector_*.sh`、`prod/switch_*.sh`、`prod/rollback_research_host.sh`、`prod/rollback_batch4_connectors.sh`、`prod/_research_host_handoff_lib.sh`、`prod/colima_launch.sh`、`prod/portwatch.sh`、`prod/watchdog.sh`）：`DALTON_ARCHIVED_PLIST_DIR`、`DALTON_BACKEND_CONTAINER`、`DALTON_BRIDGE_LOCAL_URL`、`DALTON_BRIDGE_PLIST`、`DALTON_COLIMA_WAIT_DIR`、`DALTON_DRAIN_POLL_INTERVAL_S`、`DALTON_EDGE_URL`、`DALTON_GUIDEPOINT_OWNERSHIP_FILE`、`DALTON_HEALTH_POLL_ATTEMPTS`、`DALTON_HEALTH_POLL_INTERVAL_S`、`DALTON_HOME`、`DALTON_HOMEBREW_PYTHON_312`、`DALTON_LAUNCHD_DOMAIN`、`DALTON_LAUNCHD_UID`、`DALTON_LAUNCH_AGENTS_DIR`、`DALTON_LOGS_DIR`、`DALTON_MIGRATE_MIN_FREE_KB`、`DALTON_MIGRATE_PS_BIN`、`DALTON_MIGRATE_STRICT_WRITER_CHECK`、`DALTON_NODE_BIN`、`DALTON_OPS_LOCK_OWNER_PID`、`DALTON_OPS_STATE_DIR`、`DALTON_PORTWATCH_DIR`、`DALTON_PROXY_URL`、`DALTON_PYTHON_BIN`、`DALTON_RECOVERY_SOURCE_COMMIT`、`DALTON_ROLLBACK_BRIDGE_DRAIN_TIMEOUT_S`、`DALTON_ROLLBACK_GATE_CLOSE_LOCK_TIMEOUT_S`、`DALTON_ROLLBACK_GATE_VERIFY_TIMEOUT_S`、`DALTON_ROLLBACK_IDLE_WAIT_S`、`DALTON_ROLLBACK_PROBE_RETRIES`、`DALTON_ROLLBACK_PROBE_RETRY_DELAY_S`、`DALTON_ROLLBACK_PROBE_TIMEOUT_S`、`DALTON_ROLLBACK_SERVICE_TIMEOUT_S`、`DALTON_TIMING_BUDGETS_FILE`、`DALTON_TRANSCRIPTION_LOCAL_URL`、`DALTON_TRANSCRIPTION_PLIST`、`DALTON_TRANSCRIPTION_PYTHON_BIN`、`DALTON_USAGE_NEW_LABEL`、`DALTON_USAGE_OLD_LABEL`、`DALTON_USAGE_PYTHON`、`DALTON_USAGE_SKILL_DIR`、`DALTON_USAGE_SRC_STATE_DIR`、`DALTON_USAGE_STATE_DIR`、`DALTON_USAGE_STATE_POINTER_FILE`、`DALTON_WATCHDOG_ALERT_AFTER_S`、`DALTON_WATCHDOG_LOG_FILE`、`DALTON_WATCHDOG_STATE_FILE`、`DALTON_ALPHAENGINE_MCP_POLL_INTERVAL`、`DALTON_ALPHAENGINE_MCP_PORT`、`DALTON_ALPHAENGINE_MCP_WAIT_TIMEOUT`、`DALTON_B4_MIGRATION_ARCHIVE`、`DALTON_MIGRATE_B4_BIN`、`DALTON_OPS_LOCK_FILE`、`DALTON_OPS_LOCK_HELD_FD`、`DALTON_ROLLBACK_HANDOFF_TIMEOUT_S`。
   - 宿主数据任务守护进程的发布管理（`prod/deploy_main.sh --bridge`，守护进程已加载时生效）：`DALTON_HOST_TASK_DAEMON_ENV_FILE`、`DALTON_HOST_TASK_DAEMON_PLIST_FILE`、`DALTON_HOST_TASK_DAEMON_PORT`（默认 `8952`）、`DALTON_HOST_TASK_DAEMON_DRAIN_TIMEOUT`（默认 `60` 秒）、`DALTON_HOST_TASK_DAEMON_WAIT_TIMEOUT`（默认 `30` 秒）、`DALTON_HOST_TASK_DAEMON_POLL_INTERVAL`（默认 `1` 秒）。
   - 部署前等待进行中的研究任务（`prod/deploy_main.sh`：重启研究宿主 / 研究数据桥之前等待运行中的定时任务，进入后端排空之前等待长时间研究对话；`--no-wait-long-tasks` 跳过，用于紧急部署）：`DALTON_DRAIN_LONG_TASK_MIN`（默认 `30` 分钟，对话当前工作已运行超过该时长且子智能体仍在活动时先等待）、`DALTON_DRAIN_LONG_TASK_WAIT_MAX_MIN`（默认 `60` 分钟，每处等待的上限，到时照常继续）。

#### 1.7.3 r7 之后合入 `src/`、网关与 `plugins/` 的增量环境变量定类表（共 63 项）

| 归档子表 | 变量名清单 | 代码读取位置与归档理由 |
|---|---|---|
| **A1**（+1） | `PYTHON_DOTENV_DISABLED` | `src/dalton/config_env.py`：进程启动期控制是否跳过隐式 `.env` 文件扫描 |
| **A2**（+1） | `DALTON_MEDIA_SIGNING_SECRET` | `src/dalton/share_media.py`：受控会话与公开分享媒体令牌的对称签名主密钥 |
| **A3**（+1） | `DALTON_TRUSTED_APP_ORIGINS` | `src/dalton/auth/dispatch.py`、`src/dalton/share_media.py`：额外授信的前端访问源白名单 |
| **A5**（+6） | `DALTON_ASR_STORAGE_PUBLIC_URL_BASE`、`DALTON_CHAT_UPLOAD_STORAGE_PUBLIC_URL_BASE`、`OSS_PUBLIC_URL_BASE`、`STORAGE_PROVIDER`、`DALTON_STORAGE_OBJECT_ACL`、`DALTON_UPLOADS_EXPIRE_DAYS` | `src/dalton/share_media.py`、`src/dalton/storage_bucket_rules.py`：对象存储桶策略、生命周期过期天数（`1` 或 `2` 天）与媒体回源基础地址 |
| **A6**（+11） | `DALTON_EXTRA_PLUGINS_DIR`、`DALTON_MAINTENANCE_ADMISSION_FILE`、`DALTON_MODEL_DEFAULT_TEMPLATE_PATH`、`DALTON_REDIS_DIAG_DIR`、`DALTON_MONITOR_MULTI_BINDING_PUBLISH_MODE`、`DALTON_INTEGRATION_LOCK_HTTP_GUARD`、`DALTON_CHANNEL_QUOTA_FALLBACK_ENABLED`、`DALTON_UNATTENDED_CASH_FALLBACK_ENABLED`、`DALTON_DRAIN_TARGET`、`DALTON_PENDING_FINALIZE_FLUSH_INTERVAL_MS`、`FRED_API_KEY` | `src/dalton/{plugin_loader,maintenance_gate,settings}.py`、`src/server/database/backend_drain.py`、`scripts/{dalton/ops/prod/deploy_main.sh,standalone/upgrade.sh}`、`integrations/lock_guard.py`、`integrations/dalton-channel-gateway/src/config.ts:226`、`plugins/dalton_macro/mcp.json`：宿主机挂载路径、维护门禁状态文件、咨询锁调试开关、渠道人工聊天订阅池单轮换模开关（Everflow 默认开、核心安装默认关，受 `channel_gateway` 能力门控）、后端排空目标槽位标识（默认 `default`，预留蓝绿轮换如 `blue`/`green`）、渠道网关待完成队列周期刷新间隔毫秒数（默认 `30000`，`0` 关闭定时刷新，属网关进程运行调优参数），以及 `dalton_macro` 的 `mcp.json` 预留键（`dalton_macro_mcp_server.py` 现行直连 FRED/ALFRED 免密钥公开 CSV 接口，零密钥依赖） |
| **C2**（+6） | `DALTON_DATA_TASKS_CONFIG`、`DALTON_DATA_TASK_CONTAINER_HOME`、`DALTON_DATA_TASK_CONTAINER_WORKSPACE`、`DALTON_GCAL_BACKEND`、`DALTON_TRACKER_CALENDAR_AUTOMATION_ID`、`DALTON_TRACKER_CALENDAR_OWNER_ID` | `src/dalton/data_jobs/`、`src/dalton/settings.py`：Everflow 内部确定性数据任务容器挂载路径与内部财报日历自动化通道绑定 |
| **A5**（+1，研究桥第 4 批） | `DALTON_PUBLIC_STDIO_METRICS_FILE` | `src/dalton/data_map/health.py`：公开 stdio 数据源（SEC、宏观）成功样本采样落盘路径，供第 4 批短观察统计 |
| **C1**（+14，研究桥第 4 批） | `DALTON_BATCH4_CONNECTORS_ENABLED`、`DALTON_BRIDGE_MCP_MODE`、`DALTON_DISCORD_BRIDGE_MCP_URL`、`DALTON_CAP_ESTIMATES`、`DALTON_CAP_CN_HK`、`DALTON_CAP_COMMUNITY_SOURCES`、`DALTON_ALPHAENGINE_OWNERSHIP_FILE`、`DALTON_ALPHAENGINE_MCP_URL`、`DALTON_COMMUNITY_PYTHON`、`DALTON_SHORT_OBSERVATION_METRICS_FILE`、`DALTON_RESEARCH_HOST_HEALTH_URL`、`DALTON_LEGACY_BRIDGE_HEALTH_URL`、`DALTON_RESEARCH_TOKEN`、`DALTON_OPS_CONTROLLED_PROBE` | `src/dalton/capabilities.py`、`src/dalton/research_host/`、`scripts/dalton/researchdata_bridge.py`、`scripts/dalton/research_runtime/`、`scripts/dalton/ops/prod/export_ops_status.py`：第 4 批连接器切换状态、能力开关、AlphaEngine 锁交接与短观察 |
| **A6**（+1，个人邮箱第 2 批） | `DALTON_FEISHU_PUBLIC_MAILBOX_ID` | `.env.example`、`src/dalton/settings.py`、`src/dalton/integrations/feishu_mail.py`：飞书公共邮箱地址（公共邮箱客户端只读访问的目标地址，由部署环境固定，保持在管理员网页修改范围之外） |
| **A6**（+1，个人邮箱第 2 批） | `DALTON_DIGEST_TARGET_STAGE_DIR` | `src/dalton/conversations/render.py`：晨晚报邮件附件落到工作区前使用的私有暂存目录（可选，默认用卷内自动选择的目录；只在需要指定同卷暂存位置时由部署环境设置） |
| **C2**（+1，个人邮箱第 2 批） | `DALTON_MAIL_INGEST_BACKEND` | `.env.example`、`src/dalton/settings.py`、`src/dalton/integrations/market_digest_mail.py`：晨晚报 / `funda-ai` / 图片入库邮件采集通道开关（默认 `legacy_gws`，Everflow 专属切流与回退开关） |
| **A2**（+2，MCP 网关） | `DALTON_MCP_OAUTH_PRIVATE_KEY_PEM`、`DALTON_MCP_OAUTH_PREV_PUBLIC_KEY_PEM` | `src/dalton/mcp_gateway/oauth.py`、`src/server/auth/oauth_resource.py`：MCP 网关 OAuth 2.1 RS256 签名私钥（不入库、不入仓，仅在部署环境 `.env` 配置）及密钥轮换过渡期上一把公钥 |
| **A6**（+4，MCP 网关） | `DALTON_CAP_MCP_GATEWAY`、`DALTON_PUBLIC_URL`、`DALTON_MCP_ALLOWED_REDIRECT_URIS`、`DALTON_MCP_EXTERNAL_PAID_DOC_DAILY_LIMIT` | `src/dalton/capabilities.py`、`src/dalton/mcp_gateway/oauth.py`：远程 MCP 网关能力开关（默认关闭）、公网根地址（用于 OAuth `iss` / `aud` 与发现端点推导）及额外 OAuth 回调白名单；外部账号每日付费全文篇数上限（默认 30） |
| **A6**（+3，语音转写工作器） | `DALTON_WHISPER_TIMEOUT_S`、`DALTON_WHISPER_JOB_DEADLINE_S`、`DALTON_WHISPER_MAX_UPLOAD_BYTES` | `src/dalton/transcription_service/whisper_worker.py:146-150`（`WhisperWorkerConfig.from_env`）：Whisper 单分片请求超时秒数（默认 `300`）、整任务截止超时秒数（默认 `1800`）与单次上传分段字节上限（默认 `24 MiB`），属转写容器进程运行调优参数 |
| **A3**（+1，数据库兼容回退） | `DATABASE_URL` | `src/dalton/pg_config.py:152`：后端与备份脚本在未显式配置 `DB_*` 时使用的 PostgreSQL 连接串回退变量 |
| **A5**（+3，对象存储兼容回退） | `AWS_REGION`、`S3_ACCESS_KEY_ID`、`S3_SECRET_ACCESS_KEY` | `src/dalton/consistent_backup.py:678-708`：一致性快照备份解析对象存储区域与访问密钥时的标准 S3/AWS 环境变量回退键 |
| **C1**（+3，渠道网关 Discord 历史接口） | `DALTON_DISCORD_HISTORY_MCP_TOKEN`、`DALTON_DISCORD_HISTORY_CHANNELS`、`DALTON_DISCORD_HISTORY_MCP_URL` | `integrations/dalton-channel-gateway/src/config.ts`、`src/dalton/settings.py`：后端插件 `dalton_discord_history` 连接网关的地址（两种形态默认为空，上线时显式开启；替代旧的 `DALTON_DISCORD_BRIDGE_MCP_URL`）；渠道网关 `/mcp/discord-history` 只读接口的访问令牌（留空时接口关闭，须与 `INTERNAL_SERVICE_TOKEN` 不同）与可读取的 Discord 频道 ID 白名单（逗号分隔），在宿主机网关环境文件配置，属 Everflow 专属 |
| **C1**（+2，宿主数据任务守护进程） | `DALTON_HOST_RUNNER_URL`、`DALTON_HOST_TASK_ADMIN_TOKEN` | `src/dalton/settings.py`：后端调用宿主数据任务独立守护进程的地址（留空时按默认本机地址推导）与仅后端持有的管理令牌，在 Everflow 生产 `.env` 配置，属 Everflow 专属 |
| **C1**（+1，飞书文档默认群授权） | `DALTON_FEISHU_DOC_GRANT_CHAT_ID` | `src/dalton/settings.py`：建飞书文档时默认授权的群，Everflow 专属，留空不授权群 |

---

## 2. 网页化接入方案

**本节结论**：完整沿用上游迁移 148 的逐键加密表 `deployment_settings`、启动快照机制与 Redis 跨进程同步底座，在上游目录仅增加 **3 处薄钩子**，在 Dalton 迁移中独立维护修订号元数据表与仅追加审计表，在 `src/dalton/deployment_credentials/` 自持表单元数据与管理员路由，并与 `src.dalton.capabilities` 形成「显式开关 + 成对凭据就绪」双门控闭环。

### 2.1 接入上游 `setup_settings` 机制与薄 `DALTON-HOOK` 设计

#### 现状根因定位
上游 `src/server/services/setup_settings/__init__.py:23-33` 当前通过 `DALTON-HOOK(dalton-auth)` 定义了：

```python
def self_hosted() -> bool:
    return (
        HOST_MODE == "oss"
        and not is_dalton_enabled()
        and get_dalton_auth_mode() == "oss"
    )
```

`setup.py` 在挂载免用户登录路由 `/api/v1/setup/*` 时调用 `self_hosted()`，同时在启动钩子 `boot()` 与后台同步协程 `start()` 中复用了同一个 `self_hosted()`，使得 Dalton 部署跳过了 `deployment_settings` 的启动加载与 Redis 监听；同时 `boot()` 在 `self_hosted() == False` 时返回 `ConfigReading(autodetect=False)`，维持 Dalton 的固定沙箱选择策略。

#### 最小侵入改造（上游 `setup_settings` 3 处薄钩子 + 沙箱/Vault 隔离钩子，严格匹配真实函数签名）

在 `scripts/dalton/check_hooks.sh` 的 `ALLOWED_HOOKS` 注册钩子名 `deployment-credentials`，对上游 `src/server/services/setup_settings/` 做以下三处薄委托（并在沙箱环境过滤、沙箱 Vault 文件同步剔除与 Vault 变更失效点挂载同一钩子标识，见 §2.3 与 §3.2）：

```mermaid
flowchart LR
    subgraph Upstream["上游 setup_settings 与沙箱同步（薄 DALTON-HOOK）"]
        I["__init__.py<br/>self_hosted() 保持 False<br/>loads_saved_settings(): HOST_MODE == 'oss'<br/>autodetect_sandbox(): not is_dalton_enabled()"]
        C["catalog.py<br/>key_specs() 合并 KeySpec(name, group, provider)"]
        A["apply.py + vault_invalidation.py<br/>_read_rows() 接入 REPEATABLE READ 成组快照<br/>export(rows) 后原子切换 CredentialSnapshot"]
        S["_mcp.py + assets.py + _lifecycle.py + ptc_sandbox.py<br/>沙箱环境与 Vault 文件前置剔除 + 启动即清理"]
    end

    subgraph Dalton["Dalton 独立模块 src/dalton/deployment_credentials/"]
        DC["catalog.py<br/>DaltonDeploymentFieldSpec 表单元数据、credential_group 与写入白名单"]
        DR["router.py + auth.py + store.py + snapshot.py<br/>唯一读取接口契约 + 会话管理员鉴权 + 成组快照读写 + 真实探测"]
        DH["hooks.py + sandbox_scrub.py<br/>FMP 缓存与配额隔离 + APNs/插件市场刷新 + 飞书沙箱清理 + 网关同步"]
    end

    DB[("PostgreSQL<br/>deployment_settings + dalton_deployment_settings_meta<br/>+ dalton_deployment_settings_audit + dalton_sandbox_feishu_vault_scrub")]
    RD[("Redis Pub/Sub（发布与订阅）<br/>setup_settings:changed + 60s 轮询")]

    DC --> C
    DH --> A
    DR --> DB
    DR --> RD
    RD --> I
    DB --> A
    DC --> S
```

1. **钩子 1 — `src/server/services/setup_settings/__init__.py`**：
   - `self_hosted()` 保持返回 `False`（确保上游免用户角色鉴权的 `/api/v1/setup/*` 在 Dalton 下关闭）；
   - 新增 `loads_saved_settings() -> bool: return HOST_MODE == "oss"` 供 `boot()` 与 `start()` 调用，开启启动期解密与运行期 `follow.py`（Redis `setup_settings:changed` 订阅 + 60 秒定时轮询）；
   - 新增 `autodetect_sandbox() -> bool: return not is_dalton_enabled()`，供 `apply.py` 的 `load_at_boot()`（含正常返回与异常捕获兜底）和 `_rebuild_config()` 传入 `ConfigReading(autodetect=autodetect_sandbox(), ...)` 与 `create_sandbox_config(..., autodetect=autodetect_sandbox())`，维持 Dalton 原有 `autodetect=False` 沙箱选择语义；当管理员在网页显式保存 `SANDBOX_PROVIDER` 时，由 `resolve_sandbox_provider()` 优先读取 `os.environ["SANDBOX_PROVIDER"]` 并通过 `in_reach_of(rows)` 更新可用沙箱列表。
2. **钩子 2 — `src/server/services/setup_settings/catalog.py`（配合统一批次门禁常量 `DEFAULT_MAX_BATCH`）**：
   - 上游 `KeySpec` 真实结构为 `@dataclass(frozen=True) class KeySpec: name: str; group: str; provider: str`。在 `src/dalton/deployment_credentials/catalog.py` 定义唯一开放批次常量 `DEFAULT_MAX_BATCH: BatchNumber`（步骤 2a 为 `1`，步骤 2b 切换为 `2`），供**目录投影（`merge_dalton_key_specs` 及数据库保存行过滤）、字段查询与写入白名单（`get_field_specs` / `get_field_spec` / `writable_field_names`）、存储校验（`store.py`）、连通性探测（`probes.py`）与管理路由（`router.py`）统一共用**；在 `key_specs()` 末尾调用 `merge_dalton_key_specs(base_specs)`，**仅合并 `batch <= DEFAULT_MAX_BATCH` 的 `KeySpec(name, group, provider)` 并按 `spec.name` 保序去重**（处理 `GEMINI_API_KEY`、`DEEPSEEK_API_KEY`、`FMP_API_KEY` 等重名项；对上游 `base_specs` 已含但归属更高批次的键，在数据库快照读取与 `effective_values(rows)` 导出时同样按 `batch <= DEFAULT_MAX_BATCH` 过滤数据库保存行，确保回退批次常量时库内高批次数据保持静默）。
   - `take_snapshot()` 在启动执行 `load_at_boot()` 时一次性采集进程初始环境中的已注册字段、兼容别名与 `FIRECRAWL_API_KEY*` 编号键冻结至只读字典 `_at_start`，使 `.env` 配置在步骤 2a 与步骤 2b 全程一致生效，并由 `set_outside_app(name)` 与 `export(rows)` 保证「外部 `.env` 优先锁定、删除数据库行自动卸载或回退初始环境」。
3. **钩子 3 — `src/server/services/setup_settings/apply.py`（配合 `src/server/services/vault_invalidation.py`）**：
   - **一致性快照读取与不可变引用切换**：在 `_read_rows()` 中，当 `is_dalton_enabled()` 为真时调用 `store.read_settings_snapshot()` 在单个 `REPEATABLE READ` 只读事务快照内同时读取 `(revision, rows)`，随后执行 `export(rows)` 并以单次引用赋值原子替换本进程不可变快照 `_active_snapshot`，使 Google OAuth、飞书应用与事件验签凭据及能力开关立即生效。飞书应用凭据（`"feishu_app"`）与其他凭据组走同一条读取路径：先看启动环境，再看数据库已保存值；
   - **配置重建前派生值同步与刷新失败自动重试**：在 `refresh()` 中，于 `changed = export(rows) | _unapplied` 与 `commit_dalton_snapshot(dalton_state)` 完成之后、**执行 `_rebuild_config()` 展开 `mcp.json` 之前**，先调用 `changed |= sync_sec_identity_env()` 将最新 SEC 派生身份写入进程环境（确保 `_rebuild_config()` 构建的 `config.mcp` 与 `follow_config()` 立即取得当次解析值），待 `_reset_market_data()` 和 `_rebuild_config()` 执行完毕后、**`_unapplied = set()` 清空之前**调用 `await on_deployment_settings_refreshed(changed, rows, revision)`。若任一步骤抛出异常，`_unapplied` 保留已变更键名，下一轮 60 秒轮询或 Redis 通知会再次把这些键带入 `changed` 重试直至成功；
   - **启动期同步**：在 `load_at_boot()` 完成 `exported = export(rows)` 与 `commit_dalton_snapshot()` 后（**位于 `clear_config_cache()` 与主配置加载之前**）调用 `sync_sec_identity_env()` 与 `on_deployment_settings_boot_loaded(exported, rows, revision)`，使启动时加载的凭据快照、派生环境变量与后续 MCP 配置展开立即对齐。

#### Dalton 侧字段注册表结构（`src/dalton/deployment_credentials/catalog.py`）

显示标签、是否密钥、凭据组归属、表单控件类型及写入白名单全部维护在 Dalton 自持的 `DaltonDeploymentFieldSpec` 注册表中（向下投影出 `KeySpec(name, group, provider)` 供上游 `catalog.py` 合并；个人连接器需要在本页展示的 `DALTON_CAP_*` 能力开关直接导入 `docs/dalton/features/google-workspace-official.md` 导出的能力键常量与元数据注册）：

| 字段属性 | 类型 | 说明 |
|---|---|---|
| `name` | `str` | 对应的环境变量名（如 `DALTON_GOOGLE_OAUTH_CLIENT_ID`、`DALTON_FEISHU_ENCRYPT_KEY`） |
| `group` / `provider` | `str` | 投影给上游 `KeySpec(name, group, provider)` 的分组名与提供商标识 |
| `section` | `str` | 页面卡片分组标识：`calendar_mail`（个人连接器客户端凭据）、`feishu_app`（飞书开放平台应用与事件验签）、`market_sec`（金融数据与 SEC 合规）、`web_search`（网页搜索与抓取）、`sandbox`（代码执行沙箱底座）、`general_policy`（部署品牌、团队策略与协作开关）、`extensions_push`（外部插件市场与移动推送）、`channels`（消息渠道机器人）、`llm_embedding_asr`（兜底模型、向量与语音转写） |
| `label_zh` / `label_en` | `str` | 中英文界面显示标签（放在 Dalton 侧表，保持上游 `KeySpec` 签名不变） |
| `secret` | `bool` | 是否为敏感密钥（放在 Dalton 侧表）：为 `True` 时使用密码框录入且接口零字符回显（含 Google Client Secret、飞书 App Secret、飞书 Encrypt Key 与 Verification Token、`FMP_API_KEY`、搜索抓取与云沙箱密钥、`PLUGIN_MARKETPLACE_TOKEN`、`APNS_PRIVATE_KEY`）；为 `False` 时作为受控配置项回显当前生效文本或布尔状态 |
| `credential_group` | `str \| None` | 成组凭据标识（第 1 批开放 `google_oauth`、`feishu_app`、`feishu_event`；第 2 批开放单键/探测组 `sec_identity`、`fmp`、`tavily`、`serper`、`exa`、`bocha`、`parallel`、`daytona`、`e2b`，动态密钥池组 `firecrawl_keys`，以及多键组合 `plugin_marketplace`、`apns`；第 3 批开放 `discord_bot`），同一组按唯一来源与同一 `revision` 原子读取；其中 `google_oauth`、`feishu_app`、`apns` 为整组必填（`pair_required=True`），`feishu_event`、`plugin_marketplace`、`discord_bot` 支持按规则选填（`pair_required=False`，`discord_bot` 单填 `APPLICATION_ID` 缺 `BOT_TOKEN` 时返回 `422 incomplete_credential_group`） |
| `pair_with` | `str \| None` | 双键成对凭据伙伴键名（如 `DALTON_GOOGLE_OAUTH_CLIENT_ID` ↔ `DALTON_GOOGLE_OAUTH_CLIENT_SECRET`、`DALTON_FEISHU_APP_ID` ↔ `DALTON_FEISHU_APP_SECRET`、`DALTON_DISCORD_BOT_TOKEN` ↔ `DALTON_DISCORD_APPLICATION_ID`），供前端双输入框联动展示 |
| `input_kind` | `Literal["secret", "secret_list", "text", "url", "boolean", "boolean_one", "select", "textarea"]` | 前端控件类型：通用开关使用 `boolean` 三态编码（开启存 `"true"`、关闭存显式 `"false"`、点击「恢复默认」执行 `DELETE` 删行）；`DALTON_BUDGET_GATE` 使用 `boolean_one`（开启存 `"1"`、关闭或恢复默认执行删行）；`FIRECRAWL_API_KEY` 动态池使用 `secret_list`（网页写入上限 16 槽，旧 `.env` 环境保留全量连续槽位展示与探测）；`APNS_PRIVATE_KEY` 使用多行密文框 |
| `owner` | `CredentialOwner` | 字段归属主体（12-02 新增）：`"platform"`（平台底座与顶层总开关）、`CapabilityOwner`（绑定 `src.dalton.capabilities:CapabilityId` 及可选运行期谓词）、`PluginOwner` / `WebProviderOwner`（绑定插件 `deployment_blueprints` 或网页搜索服务商清单）、`LlmProviderOwner`（绑定编译后模型目录中的启用厂商 ID） |
| `profiles` | `frozenset[DeploymentProfile]` | 部署形态集合（由 `src.dalton.profile.resolve_profile()` 判定，统一收敛为 `{CORE, EVERFLOW}` 双形态共用，具体字段显隐交由 `owner` 按能力、插件与模型目录启用状态统一决定） |
| `requires_restart` | `Literal["none", "next_turn", "new_sandbox", "rebuild_edge", "sandbox_hint", "gateway_hint", "transcription_hint"]` | 保存成功后的生效时机分类标识（`none`=当前进程立即生效并经通知同步〔第 4 批步骤 4e 起 `BRAND_NAME` 切为 `none`，SPA 主界面即时生效〕，`next_turn`=下一轮对话生效，`new_sandbox`=对新建计算机生效，`sandbox_hint`=后端立即生效、新建或重新创建的工作区电脑使用新值并附「管理计算机」操作入口，`gateway_hint`=后端已保存、渠道网关启动拉取生效并在页面提示重启渠道网关命令，`transcription_hint`=后端已保存、核心版 `transcription` 容器启动拉取生效并在页面提示排空或重启转写容器） |
| `test_kind` | `str \| None` | 连通性与凭据校验器标识（第 1 批 `google_oauth`、`feishu_app`；第 2 批共 10 类；第 3 批新增 `discord_bot`；第 4 批新增 `llm_provider`、`embedding`、`whisper_asr`） |
| `batch` | `Literal[1, 2, 3, 4]` | 部署级凭据上线批次号（个人连接器能力与批次以个人连接设计为准） |

#### 凭据归属声明与按启用状态动态汇总（12-02 设计调整）

为使「设置 → 团队管理 → 集成凭据」仅展示当前部署实际开启功能所需的配置项，全部部署级凭据按「谁需要它」划分为四类归属，核心安装与 Everflow 共用同一套归属求值逻辑（形态差异仅由 `src.dalton.capabilities` 默认能力、插件启用状态与模型目录体现）：

| 类别 | 字段清单 | 归属主体（`owner`） | 代码与配置位置（`文件:行号`） |
|---|---|---|---|
| **a. 平台底座** | A 类基础设施、认证根密钥、数据库/缓存/存储与网关进程拓扑（共 290 项，保留 `.env`）；B 类固定协议/环境项（22 项，保留 `.env`） | 平台环境底座（`.env`） | `docs/dalton/features/deployment-credentials.md:35-296,658-672,1184-1199`；`scripts/standalone/init.sh:1` |
| **a. 平台底座（网页通用与策略 7 项）** | `BRAND_NAME`、`DALTON_TIMEZONE`、`DALTON_DISABLED_PROVIDERS`、`DALTON_ASSIST_FALLBACK_MODEL`、`DALTON_BUDGET_GATE`、`DALTON_ARTIFACT_PUBLISHING_ENABLED`；`DALTON_INVITE_EMAIL_DOMAIN`（随 `DALTON_AUTH_MODE == "local"` 展示） | `platform`（本地账号项附 `local_auth` 谓词） | `src/dalton/deployment_credentials/catalog.py:898-1002`；`src/dalton/invites.py:39` |
| **a. 平台底座（沙箱、市场与推送 9 项）** | `SANDBOX_PROVIDER` 常驻；`DAYTONA_API_KEY`、`E2B_API_KEY` 随默认或 `offered_providers` 启用展开；`PLUGIN_MARKETPLACE_URL`、`PLUGIN_MARKETPLACE_TOKEN`；`APNS_KEY_ID`、`APNS_TEAM_ID`、`APNS_PRIVATE_KEY`、`APNS_BUNDLE_IDS`（折叠选填） | `platform` / 沙箱提供商 `daytona`、`e2b` | `src/dalton/deployment_credentials/catalog.py:852-896,1034-1125`；`src/ptc_agent/config/core.py:175,226`；`src/server/services/push/config.py:15-50` |
| **a. 平台底座（顶层能力总开关 4+4 项）** | `DALTON_CAP_COLLEAGUE_SHARING`、`DALTON_CAP_CONVERSATION_ARCHIVE`、`DALTON_CAP_TRANSCRIPTION`（含锁别名 `DALTON_TRANSCRIPTION_ENABLED`）；`DALTON_CAP_CHANNEL_GATEWAY`（随网关拓扑 `CHANNEL_GATEWAY_URL` 或已开状态展示）；外加个人连接器 4 项 `DALTON_CAP_GOOGLE_CALENDAR` / `FEISHU_CALENDAR` / `FEISHU_MAIL` / `GOOGLE_GMAIL` | `platform`（顶层功能开关入口） | `src/dalton/deployment_credentials/catalog.py:207,1003-1017,1130-1144,1725-1739,1876-1890`；`src/dalton/integrations/constants.py:238-299` |
| **b. 跟能力开关走（个人连接与飞书 6 项）** | `DALTON_GOOGLE_OAUTH_CLIENT_ID`、`DALTON_GOOGLE_OAUTH_CLIENT_SECRET` → `google_calendar \| google_gmail`；`DALTON_FEISHU_APP_ID`、`DALTON_FEISHU_APP_SECRET` → `feishu_calendar \| feishu_mail \| channel_feishu \| feishu_docs`；`DALTON_FEISHU_ENCRYPT_KEY`、`DALTON_FEISHU_VERIFICATION_TOKEN` → `feishu_calendar \| feishu_mail` | `CapabilityOwner`（任一关联能力开启即展示） | `src/dalton/deployment_credentials/catalog.py:629-726`；`src/dalton/capabilities.py:106,109,118-121` |
| **b. 跟能力开关走（跨区派活 1 项）** | `DALTON_COLLEAGUE_DISPATCH_ENABLED` | `CapabilityOwner(colleague_sharing)` | `src/dalton/deployment_credentials/catalog.py:1018-1032`；`src/dalton/capabilities.py:117` |
| **b. 跟能力开关走（渠道网关父级 5 项）** | `DALTON_CAP_CHANNEL_FEISHU`、`DALTON_CAP_CHANNEL_DISCORD`、`DALTON_CAP_CHANNEL_WEIXIN`、`WEB_BASE_URL`、`DALTON_STATUS_FEEDBACK_ENABLED` | `CapabilityOwner(channel_gateway)` | `src/dalton/deployment_credentials/catalog.py:1145-1205,1270-1284,1330-1344`；`src/dalton/capabilities.py:108` |
| **b. 跟能力开关走（三渠道子项 10 项）** | 飞书 3 项：`FEISHU_SEND_CARD_TIMEOUT_S`、`DALTON_FEISHU_ENABLED`、`DALTON_FEISHU_STATUS_FEEDBACK_ENABLED` → `channel_feishu`；Discord 4 项：`DALTON_DISCORD_BOT_TOKEN`、`DALTON_DISCORD_APPLICATION_ID`、`DALTON_DISCORD_ENABLED`、`DALTON_DISCORD_STATUS_FEEDBACK_ENABLED` → `channel_discord`；微信 3 项：`DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS`、`DALTON_WEIXIN_ENABLED`、`DALTON_WEIXIN_STATUS_FEEDBACK_ENABLED` → `channel_weixin` | `CapabilityOwner(channel_feishu / channel_discord / channel_weixin)` | `src/dalton/deployment_credentials/catalog.py:1206-1269,1285-1329,1345-1390`；`src/dalton/capabilities.py:109-111` |
| **b. 跟能力开关走（对话归档向量 8 项）** | `DALTON_EMBEDDING_PROVIDER`、`DALTON_EMBEDDING_MODEL`、`DALTON_EMBEDDING_API_MODEL`、`DALTON_EMBEDDING_DIMENSIONS`、`DALTON_EMBEDDING_API_KEY`、`DALTON_EMBEDDING_TASK_TYPE_DOC`、`DALTON_EMBEDDING_TASK_TYPE_QUERY`、`DALTON_EMBED_MAX_CONCURRENCY`（自定义根地址 `DALTON_EMBEDDING_BASE_URL` 留归 A6 `.env`） | `CapabilityOwner(conversation_archive)` | `src/dalton/deployment_credentials/catalog.py:1350-1495`；`src/dalton/conversations/embedder.py:81`；`src/dalton/capabilities.py:112` |
| **b. 跟能力开关走（语音转写 Whisper 4 项）** | `DALTON_WHISPER_API_KEY`、`DALTON_WHISPER_MODEL`、`DALTON_WHISPER_RESPONSE_FORMAT`、`DALTON_WHISPER_ALLOW_NO_AUTH`（自定义根地址 `DALTON_WHISPER_API_BASE_URL` 留归 A6 `.env`） | `CapabilityOwner(transcription)` + Whisper 工作器谓词 | `src/dalton/deployment_credentials/catalog.py:1497-1580`；`src/dalton/transcription_service/worker_registry.py:276`；`src/dalton/capabilities.py:107` |
| **c. 跟插件 / MCP / 搜索清单走（行情与合规 2 项）** | `SEC_USER_AGENT`（含 3 个兼容锁别名 `EDGAR_IDENTITY` 等）→ 插件 `dalton-sec` / `langalpha-market-data`；`FMP_API_KEY` → 插件 `langalpha-market-data`（`price_data`、`fundamentals`、`macro`） | `PluginOwner("dalton-sec" / "langalpha-market-data")` | `src/dalton/deployment_credentials/catalog.py:65-77,730-759`；`plugins/dalton_sec/plugin.json:1`；`plugins/langalpha_market_data/plugin.json:1`、`mcp.json:13,26,38` |
| **c. 跟插件 / MCP / 搜索清单走（搜索抓取 6 项 + 个人插件 1 项）** | `TAVILY_API_KEY`、`SERPER_API_KEY`、`EXA_API_KEY`、`BOCHA_API_KEY`、`PARALLEL_API_KEY` → 搜索清单注册服务商；`FIRECRAWL_API_KEY`（`1..16` 密钥池）→ `web_providers.json` + 插件 `firecrawl`；`X_BEARER_TOKEN` → 插件 `alternative-data`（个人 `vault_blueprints`） | `WebProviderOwner` / `PluginOwner("firecrawl")`；`X_BEARER_TOKEN` 归个人 Vault | `src/dalton/deployment_credentials/catalog.py:78-112,761-850`；`src/tools/web/manifest.py:171`；`src/tools/manifest/web_providers.json:3-358`；`plugins/firecrawl/plugin.json:1`；`plugins/alternative_data/plugin.json:29-38` |
| **d. 跟模型厂商走（原写死 22 项 + 别名 1 项）** | 默认目录自动推导 **13 项活跃密钥**（`OPENAI`、`ANTHROPIC`、`GEMINI`〔锁别名 `GOOGLE_API_KEY`〕、`DEEPSEEK`、`XAI`、`DASHSCOPE`、`DASHSCOPE_INT`、`MOONSHOT`、`MOONSHOT_CODING`、`ZAI`、`ZAI_CN`、`ZAI_CN_CODING`、`MINIMAX`）；其余 **9 项零可见模型厂商**（`ZAI_CODING`、`MINIMAX_CODING`、`MINIMAX_CN_CODING`、`MOONSHOT_CN_CODING`、`VOLCENGINE`、`OPENROUTER`、`OPENCODE`、`GROQ`、`CEREBRAS`）随团队模型目录启用模型自动出现 | `LlmProviderOwner(provider_id)`（由合并模型目录推导） | 原 `src/dalton/deployment_credentials/catalog.py:171-194,1394-1723`；现由 `src/llms/llm.py:51-94,264-269`、`src/llms/manifest/providers.json:1`（只读）、`src/dalton/llm/native_overlay.json:1`、`src/server/services/llm/config.py:174` 推导 |

1. **最小声明与汇总机制（零数据库迁移，复用第 1–3 批底座）**：
   - **能力归属（b 类）**：通过 `src.dalton.capabilities.effective_capabilities()` 判定 `CapabilityOwner` 是否启用；前端在草稿切换顶层 `DALTON_CAP_*` 开关时当页即时展开下属字段，后端 `PUT` 基于合并草稿后的候选快照 `merged_env` 校验归属，支持「开启能力 + 填写该能力凭据」同一事务保存。
   - **插件与搜索清单声明（c 类）**：在 `src/ptc_agent/config/plugins.py:48` `ServerMeta` 与 `src/ptc_agent/config/core.py:343` `MCPServerConfig` 新增同构字段 `deployment_blueprints: list[VaultBlueprint]`（直接复用 `VaultBlueprint` 结构 `core.py:277`，与个人 `vault_blueprints` 分键存放以保持 `src/server/app/user_vault.py:62` 仅向个人保险箱返回个人密钥），插件加载时汇总部署级已启用插件与 MCP 服务声明的凭据；网页搜索与 Firecrawl 直接从 `src/tools/web/manifest.py:get_web_providers()` 读取 `env_key` 并叠加池化与探测属性（对齐上游 `setup_settings/catalog.py:43-50`）。
   - **模型厂商推导（d 类）**：`iter_active_llm_field_specs()` 遍历 `LLM.get_model_config()` 的 `flat_providers`（保持上游 `providers.json` 与 `models.json` 只读），筛选 `access_type in ("api_key", "coding_plan")`、非 `catalog_defined`、具备大写 `env_key`、`runs_manifest_models(provider)` 为真且处于启用状态的厂商，按 `display_name` 自动生成字段规格、`{provider}_llm` 单键组与 `llm_provider` 探测（`gemini` 自动附带 `GOOGLE_API_KEY` 锁别名）。
   - **管理面与读取面过滤及全集脱敏保护**：`GET`、`/test` 与 `effective_values(rows)` 仅包含当前 `is_field_owner_enabled` 为真的字段（`PUT` 提交仍关闭归属的字段返回 `422 owner_disabled`）；功能关闭期间 `deployment_settings` 已存密文原样保留，重新开启后自动恢复生效；`get_credential_group()` / `resolve_credential_group()` 契约、来源优先级 `env > saved > unset`、`d063` 审计与 Redis 广播保持原样；沙箱拒载与日志脱敏集合（`DEPLOYMENT_SECRET_ENV_NAMES`、`SERVER_ONLY_CREDENTIAL_ENV_NAMES`、`extra_snapshot_env_names()`）始终覆盖全量已知密钥（含当前未启用厂商与插件密钥）。
2. **对已上线第 1–3 批与在途 lane 163 的影响**：
   - **第 1–3 批（已上线）**：仅调整管理页显隐过滤与字段声明来源，库内已存密文、修订号与全部后端/网关读取接口原样运行；第 3 批渠道项移除 `EVERFLOW_ONLY_PROFILES` 硬编码改为跟 `channel_gateway` 及子能力走，第 2 批行情、SEC 与搜索密钥在后续步骤 `4g` 平滑迁入插件与搜索清单声明。
   - **lane 163（步骤 4c' 在途改造）**：移除 `BATCH4_FIELD_SPECS` 中 22 项手工 LLM 字段与 22 个静态 `*_llm` 组，改为 `iter_active_llm_field_specs()` 动态推导；`DALTON_EMBEDDING_BASE_URL` 与 `DALTON_WHISPER_API_BASE_URL` 移出网页归入 A6 `.env`；8 项向量参数绑定 `CapabilityOwner(CONVERSATION_ARCHIVE)`；4 项 Whisper 参数移除 `CORE_ONLY_PROFILES` 改为绑定 `CapabilityOwner(TRANSCRIPTION)` 加 Whisper 工作器谓词；第 1–3 批保留 `owner` 标注并随步骤 4d 页面联动再启用过滤；`test_deployment_credentials_env_inventory.py` 改为以 `providers.json` 全量厂商键集加归档/转写键核对 §1.3 B6 全量 38 项归档。
3. **待用户确认事项（最多 3 项，附推荐）**：
   - **`X_BEARER_TOKEN`（`plugins/alternative_data/plugin.json:30`）归属级别**：**推荐维持个人 Vault 级（`vault_blueprints`）**，待团队后续采购共享企业 X API 配额时再于该插件补一行 `deployment_blueprints`。
   - **功能关闭期间库内已存密文处理方式**：**推荐原样保留密文行，关闭期间在管理页隐藏并暂停导出至运行期环境（沙箱脱敏持续生效）**，再次开启功能时自动恢复使用。
   - **未开启顶层能力在「集成凭据」页的展示方式**：**推荐保留顶层能力总开关（归档、转写、同事共享及已配拓扑的渠道总开关），关闭时收起全部下属凭据项，草稿打开开关时当页即时展开并单次保存**。

---

### 2.2 管理员网页交互设计（「设置 → 团队管理 → 集成凭据」）

1. **统一导航位置与免密模式可见引导页**：
   - 在 `web/src/pages/Settings/sections.ts` 的 `team`（团队管理）分组下新增页签 `deploymentCredentials`（中文标题：**「集成凭据」**，英文标题：**`Integration Credentials`**，路由 `?tab=deploymentCredentials`，`minTier: 'admin'`），并在 `SettingsRail.tsx:useDaltonSettingsVisibility()` 中向可见性上下文 `DaltonSettingVisibilityContext` 透传 `isSingleUserOss`（对应 `DALTON_AUTH_MODE=oss` 免密回退模式，此时 `callerTier` 为 `null`）。
   - **多用户模式管理员门禁与免密模式静态提示页分流（对齐 AD5）**：
     - 当实例处于多用户登录模式（`DALTON_AUTH_MODE=local` 或 `supabase`，即 `isDaltonAuth === true`）时，`sections.ts:sectionShown()` 与 `Settings.tsx` 严格执行 `minTier: 'admin'` 核验——仅管理员可见并进入编辑面板，普通成员隐藏侧栏与搜索项，直接访问 `?tab=deploymentCredentials` 时跳回 `?tab=account`；
     - 当实例处于核心版单机免密模式（`DALTON_AUTH_MODE=oss`，即 `isSingleUserOss === true`）时，`sectionShown('deploymentCredentials', ctx)` 与 `Settings.tsx` 路由守卫对 `deploymentCredentials` 放行渲染**纯静态引导视图**——用户从侧栏点击「集成凭据」或访问直达链接 `?tab=deploymentCredentials` 时，直接显示 **「请先启用管理员登录模式（`DALTON_AUTH_MODE=local`）后再配置部署级集成凭据」** 说明页及 `init.sh` 切换命令（跳过挂载凭据录入表单与凭据查询请求）；同时组件兜底分支与后端 `/api/v1/dalton/deployment-settings*` 接口继续强制校验真实管理员登录会话，对 `oss` 身份一律返回 `403 Forbidden`（错误码 `login_mode_required`）。
2. **满足前端首屏体积预算与核心版检索词门禁**：
   - 前端首屏关键包体积硬上限为 `490 KiB`（`web/AGENTS.md`）。新建面板 `web/src/pages/Settings/panels/dalton/DaltonDeploymentCredentialsPanel.tsx` 在 `Settings.tsx` 中通过 `React.lazy()` 按需异步加载，首屏零体积增量。
   - 严守 `web/src/pages/Settings/__tests__/sections.capabilities.test.ts` 的能力检索门禁：`dalton-deployment-credentials` 的静态基础检索词仅包含中性词（`集成凭据 部署凭据 OAuth Google 日历 邮箱 搜索 数据源 SEC FMP integration credentials calendar email`）；渠道与平台专有词仅在 `settingSearchText(entry, t, ctx)` 中**严格依据已生效能力动态追加**——当 `channel_feishu` 已生效，或个人连接设计定义的飞书连接器能力已生效时追加 `飞书 feishu`；当 `channel_discord` 已生效时追加 `Discord discord`；当 `channel_weixin` 已生效时追加 `微信 weixin wechat`。核心版默认状态下设置搜索索引保持零专有词命中，管理员打开「集成凭据」面板正文可直接配置 Google 与飞书部署级凭据。
3. **同一页面、按分组清晰排布（附动态回调地址展示、Google 回调条件校验、飞书五态展示与验签双键独立录入）**：
   - 页面顶部展示当前部署形态（读取 `useCapabilities().profile`）、加密底座状态与当前配置修订号 `revision`。
   - **第 1 批连接器与飞书开放平台凭据卡片**：
     - 包含 **Google OAuth 2.0 客户端凭据区**（`DALTON_GOOGLE_OAUTH_CLIENT_ID`、`DALTON_GOOGLE_OAUTH_CLIENT_SECRET`）与 **飞书开放平台应用及事件验签凭据区**（应用双键 `DALTON_FEISHU_APP_ID`、`DALTON_FEISHU_APP_SECRET`，以及事件订阅验签双键 `DALTON_FEISHU_ENCRYPT_KEY`、`DALTON_FEISHU_VERIFICATION_TOKEN`）；
     - **授权回调地址动态读取与一键复制**：后端在 `GET /api/v1/dalton/deployment-settings` 中读取公开访问根地址 `PUBLIC_APP_URL`，**直接拼接个人连接设计（`docs/dalton/features/google-workspace-official.md`）定义的回调路由代码常量**动态生成 Google 与飞书标准回调地址返回前端只读展示，附「一键复制」按钮（确保管理页复制的地址与个人连接模块实际挂载的回调路由恒定一致）；
     - **内网部署的 Google 授权前置条件核验与页面说明**：Google OAuth 2.0 Web 客户端要求上述动态拼接的 Google 回调地址满足以下条件之一：① 公网可达（授权成员浏览器可访问回调地址，且后端服务可访问 `oauth2.googleapis.com`）并具备公共顶级域名后缀（如 `.com`、`.cn`、`.org`，含企业公网主域名下的子域如 `https://dalton.corp.example.com`）的 `https://` 地址；② Google 允许的本机回环地址（`http://localhost[:port]` 或 `http://127.0.0.1[:port]`）。后端在 `GET /api/v1/dalton/deployment-settings` 中返回 `google_redirect_uri_eligible` 与原因码（`raw_ip_not_allowed` / `private_tld_not_allowed` / `https_required`）；当 `PUBLIC_APP_URL` 为裸内网 IP（如 `https://192.168.1.10`）或私有后缀主机名（如 `https://dalton.internal`）时，Google 凭据区展示前置条件说明横幅，指引管理员改用合规域名重跑 `init.sh` 更新 `PUBLIC_APP_URL`，并置灰对应的 Google 连接器开关（飞书自建应用凭据照常配置启用）。管理员在此状态下保存 Google OAuth 客户端凭据时，保存照常完成，`PUT` 响应的 `warnings` 带 `google_redirect_uri_ineligible`，页面在保存提示里说明成员需等回调地址合规后才能连接 Google；
     - **飞书应用凭据与事件验签双键**：`feishu_app` 按「环境变量 > 数据库已保存值」取值。`.env` 已配置时（`source: "env"`）应用双键区只读回显当前生效 `App ID` 与密钥已配置占位符；其余情况下管理员在本页直接录入或轮换 `DALTON_FEISHU_APP_ID / SECRET`（`source: "saved"`）。飞书事件验签双键 `DALTON_FEISHU_ENCRYPT_KEY` 与 `DALTON_FEISHU_VERIFICATION_TOKEN` 未在 `.env` 配置时同样可在本页编辑；
     - **个人连接器能力开关引用与缓存刷新**：面板下方按个人连接设计导出的能力键常量与默认规则渲染三态 `boolean` 开关（开启写 `"true"`、关闭写显式 `"false"`，`source === "saved"` 时附「恢复默认」按钮提交 `null` 删行；前置凭据或回调条件未就绪时置灰说明）。管理员保存或恢复默认成功后，当前浏览器立即调用 React Query（前端异步状态与缓存管理库）的 `queryClient.invalidateQueries({ queryKey: queryKeys.dalton.capabilities() })`；`web/src/hooks/useCapabilities.ts` 配置 `refetchOnWindowFocus: true`（浏览器窗口聚焦自动重取）与 60 秒 `staleTime`（缓存保鲜时长），供团队成员同步最新能力状态（成员「设置 → 外部集成」导航与连接器卡片规则由 `docs/dalton/features/google-workspace-official.md` 负责）。
   - **第 2 批新增分区卡片、动态密钥池列表控件与生效范围提示（r12 最终定稿）**：
     - **通用锁定提示与异步收敛状态**：所有命中 `source === "env"` 的字段在蓝色徽标旁统一附操作说明：「如需改为网页管理，请在服务器 `.env` 移除该行并执行 `docker compose up -d backend` 重建后端容器」；当保存响应返回 `pending_apply: true` 或多工作进程正在经 Redis 通知同步时，卡片顶部展示琥珀色「待同步应用」状态条，直至刷新确认目标 `revision` 已生效。
     - **卡片 A：公开金融市场与 SEC 合规身份（`market_sec`）**：包含 `SEC_USER_AGENT`（公开合规请求头文本，回显当前统一解析生效值；若由 `.env` 的 `EDGAR_IDENTITY`、`DALTON_SEC_USER_AGENT` 或 `DALTON_DATA_TASK_SEC_USER_AGENT` 兼容别名锁定，徽标显式标明实际命中的环境变量名）与 `FMP_API_KEY`（机密密码框 + 官方行情端点探测按钮）；卡片下方展示清晰生效说明：**「保存后在后端立即生效；新建或重新创建的工作区电脑使用新密钥（存量 Docker 与云端电脑保留创建时的环境配置，普通停止再启动仍沿用原实例，可通过「管理计算机 → 更改规格（备份并更改规格）」重新创建电脑，或直接新建计算机；本机与受信任 SSH 电脑在下一次重连或启动时自动同步更新）」**，并提供 **「管理计算机」** 操作入口链接（点击调用现有 `openComputersPanel({ view: 'list' })` 打开计算机管理弹窗，供管理员新建计算机或选择指定电脑通过「更改规格」备份并重新创建电脑）。
     - **卡片 B：网页搜索与抓取（`web_search`）**：
       - 上半区展示 5 家搜索引擎密钥（`TAVILY_API_KEY`、`SERPER_API_KEY`、`EXA_API_KEY`、`BOCHA_API_KEY`、`PARALLEL_API_KEY`），每项独立保存、独立清除、独立探测，并分别展示 **「密钥已配置」** 与 **「服务商当前在用状态」** 双徽标——独立核心版标明默认主搜索路由为 Tavily（未配 Tavily 时自动选用首个已配密钥服务商），Everflow 标明部署默认主搜索为 Serper（已配置密钥的服务商供成员在「设置 → 对话与助手 → 网络搜索引擎」切换选用），下一轮新对话起生效；
       - 下半区为 **Firecrawl 可增删有序密钥池列表控件（`firecrawl_keys`）**（自建端点 `FIRECRAWL_BASE_URL` 留归服务器 `.env` 运维固定）：网页编辑模式下默认展示主槽位 `#1 (FIRECRAWL_API_KEY)`，点击「+ 添加备用轮换密钥」依次追加 `#2 (FIRECRAWL_API_KEY_2)` 至网页写入上限 `#16`，统一通过 `PUT` 请求的 `key_pools.firecrawl_keys` 字段整池提交；已保存槽位展示「已配置 · 网页已保存」徽标且零明文回显，支持单槽替换、单槽移除（保存时自动向前紧凑重编号）或一键清空，点击已存槽位探测时携带页面当前 `expected_revision` 以保证并发重排时命中目标槽位；当启动环境存在任一去空白后非空的 `FIRECRAWL_API_KEY` 或 `FIRECRAWL_API_KEY_k` 时（`.env` 中的空串占位或纯空白值归为未设置），整池按单一环境来源置为 `source="env"` 只读锁定，原样保留并展示全部连续非空槽位（含旧环境中超过 16 槽的连续序列，超出 16 槽时附提示「当前运行期完整启用全部 `N` 个环境槽位；网页保存模式上限为 16 槽」）并支持逐槽探测；若启动环境仅设置了非空备用槽（如 `FIRECRAWL_API_KEY_2`）而主槽 `FIRECRAWL_API_KEY` 为空，展示琥珀色诊断提示 **「服务器环境变量中的 Firecrawl 备用密钥缺少主密钥 `FIRECRAWL_API_KEY`，当前密钥池处于待启用状态」**。
     - **卡片 C：代码执行沙箱底座与云端沙箱密钥（`sandbox`）**：提供 `SANDBOX_PROVIDER` 下拉选择（`docker` / `daytona` / `e2b`）及 `DAYTONA_API_KEY`、`E2B_API_KEY`（含探测按钮）；卡片顶部常驻蓝色生效说明条：**「切换默认沙箱提供商将改变保存后新建工作区计算机的运行位置与文件驻留平台（宿主机本地 Docker 容器 ↔ Daytona / E2B 外部云沙箱），已创建的存量计算机保持原提供商底座。」** 同时执行两项云密钥保护交互：① 当 `daytona` 或 `e2b` 位于当前或草稿配置的可创建提供商范围内（即被选为默认 `SANDBOX_PROVIDER`，或已在 `agent_config.yaml` 的 `sandbox.offered_providers` 中显式开放，由 `GET` 返回 `required_cloud_providers` 标识，零存量实例同样适用）时，置灰对应平台密钥的「清除」按钮并说明「当前默认沙箱提供商或服务器 YAML 已开放列表正依赖此密钥；请先调整对应配置后再清除」（后端保存事务同步校验）；② 当数据库存在已创建的 Daytona / E2B 存量电脑（由 `GET` 返回 `existing_cloud_computer_counts`）且管理员更换（或在移出可创建范围后清除）对应平台密钥时，保存前弹出确认框提示：**「当前共有 `N` 台已创建的云端电脑按原云账号实例 ID 绑定；若新密钥属于另一云账号，这些存量电脑需要新建替代实例（同一云账号内轮换密钥继续正常重连），确认后提交保存。」**
     - **卡片 D：部署品牌、团队策略与协作开关（`general_policy`）**：集中管理 `BRAND_NAME`（网页保存后后端 `/api/v1/dalton/capabilities`、`/api/v1/dalton/public-config`、服务端分享载荷与第 4 批接入后的 SPA 主界面即时同步更新；预编译静态 `/help` 站点保持构建期中性标题）、`DALTON_TIMEZONE`（IANA 时区校验，附提示：**「下一轮对话采用新时区；自治巡检及采用部署默认时区的预算日切立即按新时区计算，已单独保存预算配置时区的账户优先沿用已存时区」**）、`DALTON_INVITE_EMAIL_DOMAIN`（随本地账号模式 `DALTON_AUTH_MODE == "local"` 展示）、`DALTON_DISABLED_PROVIDERS`、`DALTON_ASSIST_FALLBACK_MODEL`、`DALTON_BUDGET_GATE`（`boolean_one` 开关），以及三态布尔开关 `DALTON_ARTIFACT_PUBLISHING_ENABLED`、`DALTON_CAP_COLLEAGUE_SHARING`、`DALTON_COLLEAGUE_DISPATCH_ENABLED`（当 `has_capability(CapabilityId.COLLEAGUE_SHARING)` 未就绪时，前端置灰跨区派活开关并说明前置能力要求，后端写入与执行同步强制校验）。
     - **卡片 E：外部插件市场与移动推送（`extensions_push`）**：按组折叠展示 `plugin_marketplace`（`PLUGIN_MARKETPLACE_URL` 与 `PLUGIN_MARKETPLACE_TOKEN`，`PLUGIN_MARKETPLACE_URL` 仅接受纯净 `https://` 仓库或归档地址且用户凭据、查询参数与片段均为空，探测、目录校验与插件下载全程绑定同一配置 `revision` 快照；当存在已存私有仓库令牌且管理员修改仓库 URL 时，界面要求同步重新填写令牌并弹出二次确认对话框，确保令牌仅发往经管理员确认的目标仓库）与 `apns`（`APNS_KEY_ID`、`APNS_TEAM_ID`、`APNS_PRIVATE_KEY`、`APNS_BUNDLE_IDS` 四项必填组，`APNS_PRIVATE_KEY` 为多行密文框；若 `.env` 配置了 `APNS_PRIVATE_KEY_PATH` 则整组显示环境变量只读锁定）。
   - **第 3 批新增分区卡片与飞书迁移解锁交互（跟渠道能力开关动态展示）**：
     - **飞书应用双键解锁与修改 `App ID` 提示**：迁移 `d068` 将主管理员 Vault 飞书凭据迁入 `deployment_settings` 后，`DALTON_FEISHU_APP_ID / SECRET` 解除 `vault_readonly` 只读锁并转为标准 `env > saved > unset`；管理员在开启 `channel_feishu` 场景下保存飞书凭据后展示 `gateway_hint` 重启网关提示，若修改了已保存的 `DALTON_FEISHU_APP_ID`，保存前弹窗提醒「更换飞书应用后需重启渠道网关，且团队成员需按新应用重新完成飞书授权与会话绑定」（后端个人连接 `oauth_client_id` 与渠道身份 `feishu_app_id` 已自动识别应用变更）。
     - **卡片 F：消息渠道机器人与通知投递（`channels`，共 16 项，双形态共用并按 `channel_gateway` 及子能力过滤）**：仅在配置 `CHANNEL_GATEWAY_URL` 网关拓扑或已开启 `channel_gateway` 时展示顶层开关 `DALTON_CAP_CHANNEL_GATEWAY`；开启父能力后展开子开关（`DALTON_CAP_CHANNEL_FEISHU`、`DALTON_CAP_CHANNEL_DISCORD`、`DALTON_CAP_CHANNEL_WEIXIN`）、`WEB_BASE_URL`、`DALTON_STATUS_FEEDBACK_ENABLED`，并按三渠道子能力分别展开飞书超时/适配器/进度项、Discord 凭据组 `discord_bot`（附连通性探测）与微信并发/适配器/进度项；保存涉及 `gateway_hint` 的字段后展示重启渠道网关命令提示。
   - **第 4 批新增分区卡片（`llm_embedding_asr`，按模型目录与能力开关动态展示）**：
     - **卡片 G：兜底模型、向量嵌入与语音转写**：分三个折叠子区展示：① **部署级兜底模型密钥**（由合并模型目录自动推导当前启用按量 API / Coding Plan 厂商密钥，默认目录下展示 13 家活跃厂商，团队模型目录启用新厂商模型后自动出现对应密钥行；顶部说明日常团队对话推荐在「模型与供应商」配置共享密钥，本区提供系统后台任务与全局默认兜底，探测仅打目录官方地址）；② **对话语义归档与向量嵌入**（顶层三态开关 `DALTON_CAP_CONVERSATION_ARCHIVE` 常驻，开启后展开 8 项 `DALTON_EMBEDDING_*` / `DALTON_EMBED_MAX_CONCURRENCY`，附向量维度与既有索引一致提示及探测按钮；自定义根地址 `DALTON_EMBEDDING_BASE_URL` 留归 `.env`）；③ **语音转写**（顶层总开关 `DALTON_CAP_TRANSCRIPTION` 常驻，开启且采用 Whisper 工作器时展开 4 项 `DALTON_WHISPER_*` 及探测按钮，自定义根地址 `DALTON_WHISPER_API_BASE_URL` 留归 `.env`，保存后展示 `transcription_hint` 重启提示：`docker compose --profile transcription restart transcription`）。

---

### 2.3 逐键加密存储、对外读取唯一契约与整组提交机制

1. **数据库一致性快照与对外读取唯一契约（由本文唯一定义）**：
   - **数据库单快照读取（消除跨查询半新半旧竞态）**：Dalton 在 `src/dalton/deployment_credentials/store.py` 实现 `read_settings_snapshot() -> tuple[int, dict[str, str]]`：在同一个 `get_db_connection()` 连接上开启显式只读可重复读事务（`conn.transaction()` 首句执行 `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY`），利用 PostgreSQL 的 MVCC（多版本并发控制）一致性视图一次性查询 `dalton_deployment_settings_meta.revision` 与 `deployment_settings` 全表 `(name, value)` 密文行；随后在同一事务内为每行建立嵌套 `SAVEPOINT` 执行 `pgp_sym_decrypt(value, enc_key)`——单行密文损坏仅回滚当前 `SAVEPOINT` 并记录告警，若某一 `pair_required=True` 的 `credential_group` 内出现部分键解密失败则将该凭据组从返回字典中整体剔除并告警，保证数据库层每组键值严格来自同一个 `revision`。
   - **工作进程内不可变快照原子切换**：在 `src/dalton/deployment_credentials/snapshot.py` 维护进程级不可变对象 `CredentialSnapshot(revision: int, values: MappingProxyType[str, str], version: int = 0)`。启动 `boot()` 与后台 `refresh()` 读取同一 `revision` 的数据库行，每次 `apply.py` 在 `_lock` 下完成 `export(rows)` 时，以单条引用赋值原子替换 `_active_snapshot`。所有凭据组（含 `feishu_app`）都从启动环境与这份快照择源。
   - **对外唯一读取接口、返回值字段与环境变量键名权威清单**：在 `src/dalton/deployment_credentials/` 统一导出以下只读接口与不可变返回结构 `CredentialGroupResult`：
     - **返回值结构 `CredentialGroupResult`（`@dataclass(frozen=True)`）**：
       - `group: str`：凭据组标识（第 1 批为 `"google_oauth"`、`"feishu_app"`、`"feishu_event"`）；
       - `source: Literal["env", "saved", "unset"]`：本组按优先级选定的唯一来源；
       - `revision: int`：对应的配置快照修订号；
       - `ready: bool`：本组凭据是否完整有效可用（`pair_required=True` 的 `"google_oauth"` 与 `"feishu_app"` 在双键齐全合法时为 `True`；`pair_required=False` 的 `"feishu_event"` 在所选来源包含至少一项合法键时为 `True`；半套缺失或 `unset` 时为 `False`）；
       - `values: Mapping[str, str]`：按本文唯一环境变量键名索引的只读键值映射（`ready=True` 时承载所选唯一来源下的有效键值；`ready=False` 时为空映射 `{}`）。
     - **对外导出读取函数集**：
       - `get_credential_group("google_oauth") -> CredentialGroupResult`、`get_credential_group("feishu_app") -> CredentialGroupResult`、`get_credential_group("feishu_event") -> CredentialGroupResult`：同步读取当前工作进程快照；
       - `await resolve_credential_group(group_name: str) -> CredentialGroupResult`（并提供 `await resolve_feishu_app_credentials()` 与 `get_feishu_event_credentials()` 薄包装委托同一实现）：异步读取接口，直接返回与同步读取相同的结果；
       - `google_oauth_ready() -> bool`、`feishu_app_ready() -> bool`：基于 `get_credential_group()` 的就绪判定接口。
     - **第 1 批凭据组与环境变量键名唯一清单**：

| 凭据组标识（`group`） | 唯一权威环境变量键名 | 成组校验规则 | 唯一来源优先级 | 第 1 批写保护范围 |
|---|---|---|---|---|
| `"google_oauth"` | `DALTON_GOOGLE_OAUTH_CLIENT_ID`<br>`DALTON_GOOGLE_OAUTH_CLIENT_SECRET` | 双键成对必填（`pair_required=True`） | `env > saved > unset` | 命中 `env` 时整组只读 |
| `"feishu_app"` | `DALTON_FEISHU_APP_ID`<br>`DALTON_FEISHU_APP_SECRET` | 双键成对必填（`pair_required=True`） | `env > saved`（均无为 `unset`） | 命中 `env` 时锁定本组双键网页写入 |
| `"feishu_event"`（验签双键所在组） | `DALTON_FEISHU_ENCRYPT_KEY`<br>`DALTON_FEISHU_VERIFICATION_TOKEN` | 独立归属 `"feishu_event"` 组（`pair_required=False`，支持单配 `DALTON_FEISHU_VERIFICATION_TOKEN` 或双键同配） | `env > saved > unset`（组内任一键在 `_at_start` 非空时整组锁定 `env`） | 与 `"feishu_app"` 组各自择源，未命中 `env` 时网页始终可写 |

     - **全消费者收口约束与跨设计对齐**：**个人连接模块（Google 与飞书 OAuth 授权发起、回调换票、令牌刷新、飞书事件回调验签解密）、内部飞书凭据兼容端点（`POST .../feishu-credentials`）、渠道网关凭据同步接口及后续批次消费者统一通过上述 `get_credential_group()` / `resolve_credential_group()` 读取部署级凭据**，由 `src/dalton/deployment_credentials/` 集中收口进程环境变量与 `deployment_settings` 两种运行期来源。个人连接设计（`docs/dalton/features/google-workspace-official.md`）中的环境变量键名与读取优先级统一改为直接引用本文 §2.3 契约。
     - **第 2 批新增凭据组、`firecrawl_keys` 单一来源密钥池、云沙箱全量可创建提供商校验与前置能力门控契约（r12 最终定稿）**：
       1. **多键凭据组与联动写入规则**：
          - `"sec_identity"`：主写键 `SEC_USER_AGENT`，启动环境锁定检测覆盖全部 4 个相关变量 `("SEC_USER_AGENT", "EDGAR_IDENTITY", "DALTON_SEC_USER_AGENT", "DALTON_DATA_TASK_SEC_USER_AGENT")`——任一在 `_at_start` 去空白后非空即锁定 `source="env"`，按保持现状兼容的统一优先级 **`SEC_USER_AGENT` > `EDGAR_IDENTITY` > `DALTON_SEC_USER_AGENT` > `DALTON_DATA_TASK_SEC_USER_AGENT`** 基于 `_at_start` 与已提交快照 `_active_snapshot.values` 选定唯一生效值，并在字段元数据返回 `locked_by_env_key` 供前端展示命中的变量名；
          - `"plugin_marketplace"`（`PLUGIN_MARKETPLACE_URL`、`PLUGIN_MARKETPLACE_TOKEN`，`pair_required=False`，单填公开仓库/归档 URL 或双填私有 GitHub 仓库 URL + 只读 Token 均合法）：① **网页保存与探测仅接受纯净 `https://` 地址**——解析 `urlsplit(url.strip())` 要求 `scheme == "https"`、主机名合法，且 `username` / `password`（`userinfo`）、查询参数（`query`）与片段标识（`fragment`）全部为空（含 `userinfo` 返回 `422 url_contains_userinfo`，非 `https` 或含查询参数 / 片段返回 `422 invalid_marketplace_url`；私有 GitHub 仓库统一通过独立 `PLUGIN_MARKETPLACE_TOKEN` 请求头鉴权），目录加载失败与探测异常日志仅记录解析后的主机名（`urlsplit(url).hostname`）；② 仅填 Token 缺少 URL 时返回 `422 incomplete_credential_group`；③ 当库内已存有 `PLUGIN_MARKETPLACE_TOKEN` 且请求修改 `PLUGIN_MARKETPLACE_URL` 时，要求同步提交新 `PLUGIN_MARKETPLACE_TOKEN`（或显式传 `null` 清空令牌）并附 `confirm_url_rebind: true` 二次确认标记，缺少重填令牌时返回 `422 token_reentry_required_on_url_change`；④ 对外导出不可变快照 `get_marketplace_credentials() -> MarketplaceCredentialSnapshot(revision, url, token)`，使目录加载（`marketplace.py`）、清单归属核验（`source.py:lists_source`）、压缩包首跳请求（`fetch.py:_first_hop`）与连通性探测（`probes.py`）全程使用同一修订号的仓库地址与令牌；
          - `"apns"`（`APNS_KEY_ID`、`APNS_TEAM_ID`、`APNS_PRIVATE_KEY`、`APNS_BUNDLE_IDS`，`pair_required=True` 四键成组保存或成组清空；启动环境锁定检测同时纳入服务器本地路径键 `APNS_PRIVATE_KEY_PATH`，`.env` 设置该路径时整组标为 `source="env"` 只读锁定并原样保留 `push/config.py` 按需读文件逻辑）；
          - 单密钥独立探测组 `"fmp"`、`"tavily"`、`"serper"`、`"exa"`、`"bocha"`、`"parallel"`、`"daytona"`、`"e2b"`：各自独立保存、清空与探测；
          - **云沙箱全量可创建提供商密钥校验与跨账号换钥确认规则（`SANDBOX_PROVIDER`、`DAYTONA_API_KEY`、`E2B_API_KEY`）**：① 在保存事务内构造合并后的有效环境 `merged_env = environ_with(effective_values(merged_rows))`，复用运行期配置求值（`load_agent_config()` + `create_sandbox_config(..., autodetect=False)` → `sandbox.creatable_providers()` 与 `validate_sandbox_api_keys(sandbox)`，覆盖生效默认 `provider` **以及 `agent_config.yaml` 中 `sandbox.offered_providers` 显式开放的全部云提供商**）：只要合并配置下 `daytona` 或 `e2b` 仍处于可创建提供商列表（无论当前 `computers` 表中对应实例数为 `0` 还是 `> 0`，涵盖清除默认提供商密钥、默认 `docker` 但 YAML 开放 `e2b`/`daytona` 时清除对应密钥、`.env` 锁定云提供商时清除数据库密钥、以及切换默认提供商至云沙箱但缺少对应密钥全部情形），均要求对应 `DAYTONA_API_KEY` / `E2B_API_KEY` 非空，缺失时返回 `422 active_sandbox_provider_key_required`（附对应 `provider` 名称），`GET` 同步返回 `required_cloud_providers: list[str]` 供界面置灰清除按钮；② 在同一事务内查询 `computers` 表中对应 `kind IN ('daytona', 'e2b')` 且 `status <> 'deleted' AND provider_ref IS NOT NULL` 的存量云端计算机数量：当存量台数 `> 0` 且请求更换已有云密钥（新密钥指纹异于旧值）或在移出可创建提供商范围后清除该云密钥时，要求携带 `confirm_cloud_key_rotation: true` 确认标记，缺失时返回 `409 cloud_computers_reconnect_at_risk` 与 `affected_computers` 台数，`GET /api/v1/dalton/deployment-settings` 同步返回 `existing_cloud_computer_counts: {"daytona": int, "e2b": int}` 供前端展示跨账号换钥重连风险确认；
          - **跨区派活能力联动校验**：`PUT` 修改 `DALTON_COLLEAGUE_DISPATCH_ENABLED="true"`（或同事务关闭 `DALTON_CAP_COLLEAGUE_SHARING`）时，在事务内基于合并后的配置快照调用 `src.dalton.capabilities` 求值 `CapabilityId.COLLEAGUE_SHARING`，前置能力未开启时返回 `422 prerequisite_capability_disabled`。
       2. **动态编号密钥池 `"firecrawl_keys"`（`FIRECRAWL_API_KEY` + `FIRECRAWL_API_KEY_2…N`）去空白环境判定、旧环境超限兼容与 `key_pools` 独占写入契约**：
          - **数据库零改表逐行加密与网页 16 槽上限 / 旧环境全量兼容**：沿用 `deployment_settings` 一行一变量结构，第 1 槽存主键 `FIRECRAWL_API_KEY`，第 `2..m` 槽存 `FIRECRAWL_API_KEY_2`…`FIRECRAWL_API_KEY_m`。将 `MAX_FIRECRAWL_WEB_POOL_SIZE = 16` 限定用于网页写入（`PUT` 提交超过 16 项时返回 `422 pool_size_exceeded`），当 `DEFAULT_MAX_BATCH >= 2` 时将 `FIRECRAWL_API_KEY` 及 15 个备用池键 `FIRECRAWL_API_KEY_2…16` 投影注册进 `setup_settings/catalog.py:key_specs()`，并在 `take_snapshot()` 动态扫描全部匹配 `^FIRECRAWL_API_KEY(?:_([2-9]|[1-9][0-9]+))?$` 的环境变量存入 `_at_start`；
          - **去空白非空环境值统一判定整池锁定、超 16 槽旧环境运行与展示、缺主槽诊断**：对池内全部环境变量统一按 **`(_at_start.get(k) or "").strip() != ""`（去首尾空白后的非空值）** 判定外部赋值——当全部池键在 `_at_start` 中均缺失或去空白后为空串（例如 `.env.core.example` 拷贝留下的 `FIRECRAWL_API_KEY=` 空占位或纯空白字符串）时，统一归为环境未设置，整池采用数据库 `saved`（或 `unset`）并在 `environment.effective_values(rows)` 中以数据库整池槽位覆盖空占位环境键；只要任一池键在 `_at_start` 中去空白后非空，整组 `"firecrawl_keys"` 固定为 `source="env"`、`readonly=True`，`effective_values(rows)` 对池内全部键仅取去空白后的 `_at_start` 启动值（忽略数据库中历史保存的池行），任何针对池键的写入或删除返回 `409 env_locked`。统一解析函数 `resolve_firecrawl_key_pool()` 在 `source="env"` 时从 `FIRECRAWL_API_KEY`、`FIRECRAWL_API_KEY_2`…顺序读取去空白非空值直至首个缺失或空白断号（完整保留超过 16 槽的连续环境密钥，按值保序去重），在 `source="saved"` 时从同一 `revision` 的 `_active_snapshot.values` 读取 `1..16` 连续槽位并保序去重，生成同一份槽位快照供运行期 `src/dalton/web/firecrawl_dalton.py:load_firecrawl_api_keys()`、`GET` 管理页（含 `> 16` 槽全量只读展示）与 `/test` 逐槽探测共用；若 `_at_start` 主槽 `FIRECRAWL_API_KEY` 去空白为空但存在非空备用槽（如 `FIRECRAWL_API_KEY_2`），返回 `slot_count=0` 与 `pool_warning="env_backup_without_primary"` 供界面明确说明；
          - **`key_pools` 独占网页写入、持锁核验 `keep_slot` 紧凑重编号与带修订号的已存槽位探测**：Firecrawl 密钥池在网页端由 `PUT` 请求体的 `key_pools: {"firecrawl_keys": list[dict] | null}` 独占承载——通用单字段允许列表 `writable_field_names()` 排除 `FIRECRAWL_API_KEY` 及全部 `FIRECRAWL_API_KEY_2…N` 编号槽，普通 `PUT.values` 传入主槽或任意编号槽时直接返回 `422`（`reason="use_key_pools_field"`，维持整池原子重排规则）。`key_pools.firecrawl_keys` 每项为 `{"keep_slot": k}` 复用当前版本第 `k` 槽已存密文，或 `{"value": "fc-..."}` 写入新密钥（传 `[]` 或 `null` 清空整池）；在单事务获取 `pg_advisory_xact_lock` 并通过 `FOR UPDATE` 核验 `expected_revision == current_revision` 后，校验输入槽数 `<= 16` 并按当前修订已存连续槽位 `1..m_old` 解析 `keep_slot`——凡越界、非正整数或非 `saved` 状态的槽位引用立即返回 `422 invalid_slot_reference`；去空白并按值保序去重得到紧凑序列 `[v_1, v_2, ..., v_m]` 后，写入 `FIRECRAWL_API_KEY` 与 `_2..m`，**在同一事务内执行 `DELETE` 清除编号 `> m` 的旧尾部行**（清空主槽无剩余项时删除全池行），并逐键追加审计记录。同时，`POST /api/v1/dalton/deployment-settings/test` 在按槽号探测 `source="saved"` 的已存槽位时强制要求携带页面当前 `expected_revision`，在单快照读取中核验 `expected_revision == current_revision` 后再取第 `slot` 槽密钥（并发重排导致修订号推进时返回 `409 revision_conflict` 及最新 `current_revision`），确保并发保存重排后探测始终精确对应管理员界面所见的那把密钥；
          - **纯服务端专属凭据脱敏与沙箱隔离集合**：`DEPLOYMENT_SECRET_ENV_NAMES` 与 `SERVER_ONLY_CREDENTIAL_ENV_NAMES` 统一收敛纯后端驻留的敏感部署凭据（第 1 批密钥、5 类搜索密钥、全部 `FIRECRAWL_API_KEY*` 槽位、`DAYTONA_API_KEY`、`E2B_API_KEY`、`PLUGIN_MARKETPLACE_TOKEN`、`APNS_PRIVATE_KEY`、第 3 批 `DALTON_DISCORD_BOT_TOKEN`、第 4 批全部 22 项 LLM 供应商密钥、`DALTON_EMBEDDING_API_KEY`、`DALTON_WHISPER_API_KEY` 及兼容别名 `GOOGLE_API_KEY`），经 `active_deployment_secret_values()`、`managed_secret_token_values()`、`sanitize_sandbox_env_vars()`、`sanitize_mcp_client_config_server()`、`platform_secrets.py:resolve_platform_secrets()`、`redact_deployment_secrets()`、`secret_redactor.py`、`LeakDetectionMiddleware` 与宿主日志 `redact_managed_tokens()` 同步执行沙箱隔离与日志输出脱敏；`FMP_API_KEY` 保持在 `DEPLOYMENT_SECRET_ENV_NAMES` 与 `SERVER_ONLY_CREDENTIAL_ENV_NAMES` 之外，维持与当前 `.env` 配置完全一致的沙箱可见性及按值过滤行为，仅通过字段定义 `secret=True` 执行管理接口零明文回显与审计指纹记录。
     - **第 3 批凭据组收敛与能力开关写入校验**：迁移 `d068` 完成后，`"feishu_app"` 关闭 `vault_fallback` 并统一为 `env > saved > unset`；新增 `"discord_bot"` 组（`DALTON_DISCORD_BOT_TOKEN`、`DALTON_DISCORD_APPLICATION_ID`，`pair_required=False`，仅填 `APPLICATION_ID` 缺 `BOT_TOKEN` 返回 `422 incomplete_credential_group`，`BOT_TOKEN` 含 `"Bot "` 前缀或空白返回 `422 invalid_discord_bot_token`）；网页显式写入 `DALTON_CAP_CHANNEL_FEISHU="true"` 或 `DALTON_CAP_CHANNEL_DISCORD="true"` 时，在 `store.py` 事务内基于合并快照校验父能力 `CHANNEL_GATEWAY` 及对应 `feishu_app` / `DALTON_DISCORD_BOT_TOKEN` 已就绪（未就绪返回 `422 prerequisite_capability_disabled` 或 `422 channel_credentials_required`）。
     - **第 4 批凭据组与写入校验**：动态推导全部启用 LLM 厂商的 `*_llm` 单键组（`gemini_llm` 的 `env_lock_keys` 含 `GOOGLE_API_KEY`，禁用 Gemini 时一并暂停 `GOOGLE_API_KEY` 导出并保留启动快照供凭据组读取、脱敏与重新启用）、`"embedding"` 组与 `"whisper_asr"` 组（`DALTON_CAP_TRANSCRIPTION` 的 `env_lock_keys` 含 `DALTON_TRANSCRIPTION_ENABLED`）；`DALTON_EMBEDDING_BASE_URL` 与 `DALTON_WHISPER_API_BASE_URL` 留归 A6 `.env`（不入写入白名单与探测草稿），保存与探测校验从环境读取端点并经 `src/dalton/llm/egress_policy.py` 校验，切换向量提供商导致有效端点变化且已有密钥时要求同一次请求显式提交新密钥或清除密钥（`422 api_key_required_on_endpoint_change`），`"whisper_asr"` 在环境配置自定义非 `api.openai.com` 地址且关闭免鉴权时要求提供专用 `DALTON_WHISPER_API_KEY`，开启免鉴权时要求环境已配置 `DALTON_WHISPER_API_BASE_URL`；写入 `DALTON_CAP_TRANSCRIPTION="true"` 时校验转写存储与 `DALTON_TRANSCRIPTION_TOKEN` 已就绪。
   - **整组唯一来源选择顺序（`env > saved > unset`）**：
     1. **启动环境值优先（`source="env"`）**：若该组内**任一键**满足 `set_outside_app(key)`（启动快照 `_at_start[key]` 非空），整组唯一来源固定为启动环境 `_at_start`，组内全部键仅从 `_at_start` 取值；满足本组成组规则时返回 `ready=True` 及对应 `values`，`pair_required=True` 仅配单边键时返回 `ready=False, values={}`；
     2. **数据库同一修订号已保存值次之（`source="saved"`）**：当组内全部键均未出现在 `_at_start` 时，若当前 `_active_snapshot.values` 中存在该组**任一键**，整组唯一来源固定为同一 `revision` 的数据库快照行，组内全部键仅从 `_active_snapshot.values` 取值；满足成组规则时返回 `ready=True` 及该 `revision` 的 `values`，`pair_required=True` 缺省伙伴键时返回 `ready=False, values={}`；
     3. **未配置（`source="unset"`）**：启动环境与数据库快照都没有该组键时返回 `ready=False, values={}`。飞书应用凭据（`"feishu_app"`）同样只有这三种来源；异步 `resolve_credential_group("feishu_app")` 与兼容包装 `resolve_feishu_app_credentials()` （供渠道网关兼容端点 `POST .../feishu-credentials` 与研报投递调用）直接返回同步读取的结果。
2. **逐键密文行存储与整组单事务提交流程（`src/dalton/deployment_credentials/store.py`）**：
   - **沿用迁移 148 的逐键表与三态布尔落库**：`deployment_settings(name TEXT PRIMARY KEY, value BYTEA NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())` 保持一行一个 `name`；`boolean` 开关开启存 `"true"`、关闭存显式 `"false"`，点击「恢复默认」或清除普通凭据传入 `null`（空白字符串仅对非布尔凭据规范化为 `None`）时执行 `DELETE FROM deployment_settings WHERE name = %s` 删行。
   - **单连接单事务整组提交流程**：管理员 `PUT /api/v1/dalton/deployment-settings` 在**同一个 `get_db_connection()` 连接与同一个 `conn.transaction()` 事务**内依次执行：
     1. 获取事务级咨询锁 `SELECT pg_advisory_xact_lock(hashtext('dalton_deployment_settings'))`；
     2. 锁定并读取 Dalton 元数据表 `SELECT revision FROM dalton_deployment_settings_meta WHERE singleton = TRUE FOR UPDATE`；核对请求携带的 `expected_revision`，版本不一致时立即返回 `409 Conflict`（错误码 `revision_conflict`）；
     3. 在同一事务游标读取现有 `deployment_settings`，结合启动快照 `_at_start` 校验：单键或所属组任一键被 `set_outside_app(name)` 锁定时返回 `409 env_locked`；对涉及的每个 `pair_required=True` 的 `credential_group` 执行整组完整性校验，合并结果须整组完整有效或整组清空（半套配置返回 `422 incomplete_credential_group`），`pair_required=False` 的 `feishu_event` 组支持单键或双键写入与清除；
     4. 对发生实质变更的行逐行执行 `INSERT INTO deployment_settings (name, value, updated_at) VALUES (%s, pgp_sym_encrypt(%s, %s), NOW()) ON CONFLICT (name) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()` 或 `DELETE FROM deployment_settings WHERE name = %s`；
     5. 当存在至少一项实质变更时，更新 `dalton_deployment_settings_meta` 的 `revision = revision + 1, updated_at = NOW(), updated_by = actor_user_id`，并在同一事务内向 `dalton_deployment_settings_audit` 批量追加审计记录；
     6. **事务提交（Commit）完成后的刷新与成功响应语义**：数据库事务提交后，在 `try ... except ... finally` 结构中调用 `await setup_settings.apply.refresh()` 刷新本工作进程；`finally` 块始终执行 `await publish_changed()` 通知其余工作进程同步最新修订号。若本进程 `refresh()` 回调抛出异常，异常键保留在 `_unapplied` 供后续轮询重试，接口记录告警日志并照常返回 `200 OK`（响应携带已提交的 `revision`、`pending_apply: true` 与 `warnings: ["local_refresh_deferred"]`），准确反映数据库已持久化提交的真实状态。
3. **统一三态来源优先级（环境 > 数据库已保存值 > 未配置）**：
   每个字段在接口响应中标识 `source`（取值 `"env"` | `"saved"` | `"unset"`），§2.3、§2.4 兼容端点与 §2.5 就绪判定严格共用同一优先级顺序：

| 优先级与状态 | 判定条件 | 运行期生效值（整组唯一来源） | 网页界面展示行为 | 写入接口保护行为 |
|---|---|---|---|---|
| **1. 环境变量锁定（`source: "env"`）** | 单键或所属 `credential_group` 任一键满足 `set_outside_app(key)`（启动快照 `_at_start` 非空） | 整组仅采用 `_at_start` 启动环境值 | 展示蓝色徽标 **「由服务器环境变量提供（只读）」**；密钥项显示固定占位符 `••••••••`，输入框与恢复默认按钮置为禁用 | 请求尝试写入或清除该键及同组任一键时直接返回 `409 Conflict`（错误码 `env_locked`） |
| **2. 网页数据库已保存值（`source: "saved"`）** | 未命中环境锁定，且 `deployment_settings` 表中存在该键（或同组任一键，含布尔显式 `"true"` / `"false"`） | 整组仅采用同一 `revision` 的 `_active_snapshot.values` 解密值，并导出至 `os.environ` | 展示绿色徽标 **「已在网页配置」** 及更新时间；密钥项展示「已加密保存，输入新值可覆盖」，布尔项展示当前显式开/关态并附「恢复默认」按钮 | 传入新值或切换布尔 `"true"`/`"false"` 时更新密文行并递增 `revision`；点击「清除 / 恢复默认」传 `null` 执行 `DELETE` 删行 |
| **3. 未配置 / 默认（`source: "unset"`）** | 以上来源均无该键 | 读取代码、YAML 或部署形态默认值 | 展示灰色徽标 **「默认 / 未配置」**，布尔开关显示个人连接设计或部署形态定义的默认开闭状态 | 提交值后插入密文行（关闭布尔开关写入 `"false"`）并转为 `"saved"` |

---

### 2.4 后端运行期立即生效链路与计算机侧创建 / 重连注入机制（r12 最终定稿）

严格对照各模块的真实读取路径与沙箱生命周期（`src/server/services/setup_settings/apply.py`、`src/data_client/fmp/{__init__,fmp_client,data_source}.py`、`src/data_client/{market_data_provider,registry}.py`、`src/dalton/sec_identity.py`、`plugins/dalton_sec/mcp.json`、`src/dalton/data_jobs/task_config.py`、`src/dalton/budget/service.py`、`src/ptc_agent/core/mcp_registry.py`、`src/ptc_agent/core/sandbox/{ptc_sandbox,reconnect}.py`、`providers/{docker,ssh,local,daytona,e2b}.py`），逐项明确修改 `.env`（重建容器生效）与网页保存（后端立即生效、工作区电脑在新建或重新创建时取得新值）的工程机制：

| 问题类别与涉及变量 | 现状代码机理核查结论 | 定稿工程改造方案（r12） | 实际生效时机 |
|---|---|---|---|
| **① SEC 合规身份兼容顺序、重建前派生同步与沙箱双变量注入**<br>`SEC_USER_AGENT` / `EDGAR_IDENTITY` / `DALTON_SEC_USER_AGENT` / `DALTON_DATA_TASK_SEC_USER_AGENT` | `src/dalton/sec_identity.py:12` 默认值为 `DaltonResearch sec-contact@example.com`，通用解析顺序为 `SEC_USER_AGENT > EDGAR_IDENTITY`；`src/tools/sec/edgar.py:46` 导入期调用 `ensure_edgar_identity_env()` 写入默认占位符；`apply.py:175` 在 `on_deployment_settings_refreshed` 之前先执行 `_rebuild_config()`；`plugins/dalton_sec/mcp.json:13` 当前仅声明 `SEC_USER_AGENT`；`probes/sec.py:210,286` 直读 `DALTON_SEC_USER_AGENT`；`task_config.py:122,278` 逐键原样转发旧别名；`sec_proxy.py:24` 使用硬编码值。 | 1. **从启动快照与已提交快照纯函数解析，覆盖后端、代理与数据任务容器**：`src/dalton/sec_identity.py:resolve_sec_user_agent()` 固定默认值为 `DaltonResearch sec-contact@example.com`，在已初始化 `setup_settings` 快照的后端进程内直接从冻结启动环境 `_at_start` 与已提交 `_active_snapshot.values` 按 **`SEC_USER_AGENT` > `EDGAR_IDENTITY` > `DALTON_SEC_USER_AGENT` > `DALTON_DATA_TASK_SEC_USER_AGENT` > 默认占位符** 单次求值（独立子进程回退读 `os.environ`），使网页换值或清除时即时回落最新生效值；`edgar.py`、`probes/sec.py`、`sec_proxy.py` 与 `task_config.py:collect_container_data_task_env()` 统一调用该函数，数据任务容器转发同步写入上述全部 4 个 SEC 键；<br>2. **先同步派生值再展开 MCP 配置，并补齐 `dalton_sec/mcp.json` 双变量传递**：移除 `edgar.py:46` 导入期写环境逻辑，在 `load_at_boot()` 与 `refresh()` 完成 `export(rows)` + `commit_dalton_snapshot()` 后、**调用 `_rebuild_config()` 展开 `mcp.json` 之前**执行 `changed |= sync_sec_identity_env()` 将同一解析结果写入后端进程环境 `SEC_USER_AGENT` 与 `EDGAR_IDENTITY`；同时在 `plugins/dalton_sec/mcp.json` 的 `env` 中并列声明 `"SEC_USER_AGENT": "${SEC_USER_AGENT}"` 与 `"EDGAR_IDENTITY": "${EDGAR_IDENTITY}"`（`dalton_sec_mcp_server.py` 默认值对齐为 `DaltonResearch sec-contact@example.com`），使 `PTCSandbox._build_sandbox_env_vars()` 与 `converge_env()` 将两个变量一并传给工作区电脑。 | **后端当前进程立即生效**，其余进程经 Redis 通知（60 秒轮询兜底）收敛；数据任务在下次拉起容器生效；工作区电脑在**新建或重新创建**（本机与受信任 SSH 在下一次重连）时取得新值。 |
| **② 运行期模块常量、APNs 退役排空切换、插件市场同修订绑定/主机名日志与部署时区优先级**<br>`PLUGIN_MARKETPLACE_URL/TOKEN`、`APNS_*`、`DALTON_TIMEZONE` | `src/server/services/plugins/{marketplace,fetch,source}.py` 分散读取模块全局 `PLUGIN_MARKETPLACE_URL/TOKEN`，且 `marketplace.py:596,598` 异常日志记录完整 `url`；`push/notify.py:108` 先调 `get_apns_client()` 再并发调用 `send()`，而 `apns.py:120` 在 `_sending` 互斥锁上排队发送；`settings.py:593` 仅在核心安装读取 `DALTON_TIMEZONE`，`budget/service.py:487` 优先取已存预算配置行的 `timezone`。 | 1. **插件市场纯净 HTTPS 校验、同修订快照传递与仅主机名日志**：网页保存与探测仅接受 `scheme == "https"` 且无 `userinfo`、无查询参数、无片段标识的地址；新增 `get_marketplace_credentials() -> MarketplaceCredentialSnapshot(revision, url, token)`，在目录加载（`marketplace.py:load_marketplace`）、插件安装更新入口（`source.py` 一次性捕获快照同时传入 `lists_source(..., marketplace=mp_cfg)` 与 `fetch_plugin_source(..., marketplace=mp_cfg)` → `fetch.py:_first_hop` / `_catalog_tree`）及连通性探测（`probes.py`）入口处单次读取并显式向下传递，配合缓存键 `f"{_CACHE_PREFIX}r{mp_cfg.revision}:{mp_cfg.url}"`，同时将 `marketplace.py` 与 `probes.py` 的失败日志统一收敛为仅记录解析后的主机名（`urlsplit(url).hostname`）；<br>2. **APNs 退役状态机覆盖已取旧实例与排队调用**：为 `ApnsClient` 增加 `_retired: bool` 与 `_in_flight: int` 计数。`replace_apns_client()` 在 `_client_lock` 下置空 `_client` 并将旧实例标为 `old._retired = True`（此时若 `old._in_flight == 0` 立即执行 `await old.aclose()`）：① 已持有 `_sending` 锁正处于单次 `5s` HTTP/2 请求途中的调用跑完当前请求，在 `finally` 归零 `_in_flight` 时自动触发 `await old.aclose()`；② 在 `notify.py:108` 已拿到 `old` 引用但尚未进入 `_sending`、或正在 `old._sending` 锁前排队等待的调用，在 `_take_turn()` 前后检测到 `self._retired == True` 时改为调用 `await get_apns_client()`——换钥场景透明转交新客户端按新密钥发送，清钥场景在确认 `not push_available()` 后干净结束单次发送；`.env` 配置 `APNS_PRIVATE_KEY_PATH` 时保持 `push/config.py` 按需读文件逻辑；<br>3. **双形态时区缓存刷新与预算时区优先级对齐**：`src/dalton/settings.py:get_dalton_config()` 对双形态开放 `DALTON_TIMEZONE` 覆盖，刷新时执行 `get_dalton_config.cache_clear()`；自治巡检与采用部署默认时区的预算日切按最新部署时区计算，已单独保存预算配置时区的账户继续优先使用其已存时区（`budget/service.py:487`）。 | `DALTON_TIMEZONE` 为**下一轮对话生效**（自治巡检与默认时区预算日切立即重算，已存预算时区优先）；APNs（含已取旧实例的排队推送）与插件市场在**当前进程立即生效**，其余工作进程经 Redis `setup_settings:changed` 通知（60 秒轮询兜底）收敛。 |
| **③ FMP 后端客户端缓存/配额指纹隔离、沙箱现状保持与云沙箱全量可创建提供商保护（§7 复核项 1 最终定案）**<br>`FMP_API_KEY`、`SEC_USER_AGENT`、搜索密钥、`SANDBOX_PROVIDER`、`DAYTONA_API_KEY`、`E2B_API_KEY` | 1. **后端缓存与配额状态**：`fmp_client.py:139` 使用全局固定键 `_QUOTA_KEY = "fmp:quota_exhausted"`，`market_data_provider.py:398` 无参调用 `quota_marker_reset()`，`fmp_client.py:313,350` 内存缓存键未绑定密钥指纹且退役实例仍可写缓存；<br>2. **沙箱环境现状注入机理**：新建及更改规格重建的托管电脑在 `ptc_sandbox.py:586` 注入 `mcp.json` 声明的环境键（声明 `sandbox.platform_secrets` 时走云端托管机密绑定，`ptc_sandbox.py:522`）；本机（`local`）与受信任 SSH 在重连时（`reconnect.py:144,314`）经 `converge_env()` 更新 `env.{json,sh}` 并按需重启 `supervisor`；存量 Docker（`docker.py:193`）与 Daytona / E2B 普通停启复用原实例及创建期环境；<br>3. **云沙箱密钥依赖**：`config/utils.py:245` 保留 YAML `offered_providers`，`config/core.py:884` 启动时逐一要求所有可创建云提供商具备有效密钥。 | 1. **FMP 后端缓存、行情路由预检与 `429` 配额标记统一按密钥指纹隔离**（见 2.4.1）：`FMPClient` 按 `key_fp = SHA-256(api_key)[:12]` 隔离内存缓存键与 Redis 每日配额键 `f"fmp:quota_exhausted:{key_fp}"`，`quota_marker_reset(key_fp=None)` 默认从 `resolve_fmp_api_key()` 计算当前生效密钥指纹以无缝适配 `market_data_provider.py:398` 无参预检，`retire()` 清空缓存并约束在途与退役后调用；<br>2. **沙箱侧维持现状可见性与按值过滤范围，明确「管理计算机」重建路径**（见 2.4.2）：`FMP_API_KEY` 保持在脱敏与按值过滤集合之外，沙箱行为与今天 `.env` 完全一致；换钥后存量托管沙箱持有旧值属已知现状，页面说明「新建或重新创建的工作区电脑使用新密钥」并提供打开「管理计算机」弹窗执行新建计算机或「更改规格」重建电脑的入口（原代理与热下发移入 §9 附录）；<br>3. **云沙箱密钥覆盖全量可创建提供商校验**：保存事务复用运行期提供商求值，要求合并配置下全部可创建云提供商（含默认提供商及 YAML `offered_providers`，零实例同样校验）均持有非空密钥，并在存在存量实例时要求确认跨账号换钥重连风险。 | `FMP_API_KEY`：后端收敛后**立即生效**（换钥启用新缓存与新配额桶）；沙箱侧**新建或重新创建的工作区电脑使用新密钥**（本机与受信任 SSH 在下一次重连时同步）；搜索密钥：**下一轮对话生效**；`SANDBOX_PROVIDER` 与云沙箱密钥：**新建沙箱**（及同账号重连）生效。 |
| **④ 独立进程服务（第 1 批飞书兼容端点、第 3 批网关启动拉取、第 4 批转写服务启动拉取与重启提示定稿）**<br>`DALTON_FEISHU_APP_ID/SECRET`、`DALTON_DISCORD_BOT_TOKEN/APPLICATION_ID`、`DALTON_WEIXIN_*`、`DALTON_WHISPER_*` | 网关 `main.ts:174` 与核心版转写容器 `transcription_service/app.py:273` 均在进程启动阶段一次性校验配置并初始化工作器（Everflow 转写固定走宿主机 `seed_asr`）；`transcription_service` 现有启动流程尚无后端拉取接口，且 `whisper_worker.py:90,278` 会将回退 `OPENAI_API_KEY` 发往自定义地址或免鉴权端点。 | 1. **第 1 批（已上线）**：兼容端点 `POST /api/v1/dalton/channels/internal/data-task-notifications/feishu-credentials` 调用 `resolve_feishu_app_credentials()`，原样保持 `200 + {"credentials": ...}` 包络与服务令牌鉴权；<br>2. **第 3 批（已上线）**：迁移 `d068` 将主管理员 Vault 飞书凭据迁入 `deployment_settings`，`report_delivery.py:642` 收口至 `resolve_feishu_app_credentials()`；渠道网关通过 `POST /api/v1/dalton/channels/internal/runtime-credentials` 启动拉取并配合 `gateway_hint` 重启提示；<br>3. **第 4 批（定稿）**：后端新增 `POST /api/v1/dalton/transcriptions/internal/runtime-credentials`（`DALTON_TRANSCRIPTION_TOKEN` 鉴权），核心版 `transcription` 容器启动前拉取一次填充未显式注入的 Whisper 配置，收紧自定义端点密钥隔离，仅缺转写密钥时保留存量磁盘任务只读查询，网页保存后通过 `transcription_hint` 提示排空或重启容器（运行期轮询热轮换移入 §9 留待排期）。 | 后端网页保存经 Redis **立即热生效**；渠道网关与核心版转写容器**启动拉取生效**，在途转写任务继续按启动快照跑完，网页改配置后按页面提示重启对应服务加载新值。 |

#### 2.4.1 FMP 后端客户端缓存、行情路由无参预检与 `429` 配额标记指纹隔离规则

1. **按密钥指纹统一隔离客户端内存缓存、行情路由预检与每日配额熔断桶（`src/data_client/fmp/{__init__,fmp_client,data_source}.py`、`src/data_client/market_data_provider.py`）**：
   - 定义统一指纹函数 `fmp_key_fingerprint(api_key: str) -> str`（计算 `hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:12]`）。`FMPClient.__init__` 在读取生效 `api_key`（优先显式参数，默认调用 `resolve_fmp_api_key()`——后端已加载 `src.dalton.deployment_credentials` 快照时读取当前修订的 `get_credential_group("fmp")`，沙箱子进程或快照初始化前阶段回退读取 `os.getenv("FMP_API_KEY")`）时记录 `self._key_fp = fmp_key_fingerprint(self.api_key)`；
   - **响应缓存按密钥指纹隔离及退役实例在途与新请求处理**：将 `_make_request()` 的内存缓存键升级为 `f"{self._key_fp}:{version or self.DEFAULT_VERSION}:{endpoint}:{json.dumps(params, sort_keys=True)}"`。`FMPClient.retire()` 设置 `self._retired = True` 并立即清空 `self._cache` 与 `self._cache_timestamps`（当 `self._in_flight == 0` 时立即关闭连接池）：① 退役发生时已进入 `_request()` 的在途请求继续完成当次 HTTP 响应，跳过向 `self._cache` 写回（仅在 `use_cache and data and not self._retired` 时写入缓存），并在 `finally` 归零 `self._in_flight` 时自动关闭旧连接池；② 退役后若有持有旧客户端引用的调用方再次发起新的 `_make_request()`，检测到 `self._retired` 为真时直接转交 `await get_fmp_client()` 按最新生效密钥（及其缓存和配额桶）执行，若当前密钥已清除则抛出 `FMPRequestError`；
   - **每日配额耗尽标记分桶与行情路由无参 `quota_marker_reset()` 适配**：将 `fmp_client.py` 的 Redis 配额熔断键升级为 `_quota_key(key_fp: str) -> str`（格式 `f"fmp:quota_exhausted:{key_fp}"`），函数签名定义为 `async def quota_marker_reset(key_fp: str | None = None) -> Optional[datetime]` 与 `async def trip_quota_marker(status: int, reset_epoch: Optional[float] = None, *, key_fp: str | None = None) -> datetime`：`FMPClient._make_request()` 与 `_request()` 显式传入 `key_fp=self._key_fp`；当 `market_data_provider.py:398` 执行无参调用 `await quota_marker_reset()` 时，函数内部读取当前 `resolve_fmp_api_key()`（未配置时返回 `None`，已配置时计算 `fmp_key_fingerprint(key)`），并在 `market_data_provider.py` 与 `FMPDataSource` 单次请求链路使用同一生效密钥，保证行情路由预检查与实际发请求的 `FMPClient` 始终核对同一个配额指纹桶（TTL 保持至美东时间 15:00 日切或上游响应头指定的重置时刻）。当旧密钥触发 HTTP `429` 或 HTTP `200` `"Limit Reach"` 后，管理员保存新密钥即可立即命中全新配额桶恢复行情服务。
2. **后端全量调用方收口与缺省密钥回退行为**：
   - 后端 `src/data_client/registry.py:_fmp_available()`、`src/data_client/market_data_provider.py`、`src/server/app/{calendar,market_data}.py`、`src/tools/sec/earnings_call.py`、`src/dalton/coverage/service.py` 与 `src/dalton/watchlist/consensus.py` 统一通过 `resolve_fmp_api_key()` 与 `get_fmp_client()` 读取当前修订生效密钥；缺省或已在网页清除 `FMP_API_KEY` 时，行情链、新闻链、经济日历与常规财务报表自动使用免密钥 `yfinance` / `tickertick` 数据源，FMP 独有接口返回既有结构化待配置状态。

#### 2.4.2 工作区计算机生效机制、已知现状与「管理计算机」重建操作入口

1. **保持现状沙箱可见性、按值过滤行为与内置服务配置**：
   - `FMP_API_KEY` 保持在 `DEPLOYMENT_SECRET_ENV_NAMES` 与 `SERVER_ONLY_CREDENTIAL_ENV_NAMES` 之外，`plugins/langalpha_market_data/mcp.json` 原样声明 `FMP_API_KEY`，其在工作区沙箱内的可见性、内置 MCP 服务（`price_data`、`fundamentals`、`macro`）启用行为与按值过滤表现同今天 `.env` 配置保持完全一致；
   - `plugins/dalton_sec/mcp.json` 并列声明 `"SEC_USER_AGENT": "${SEC_USER_AGENT}"` 与 `"EDGAR_IDENTITY": "${EDGAR_IDENTITY}"`。管理员在网页保存或更新 `FMP_API_KEY`、`SEC_USER_AGENT` 后，`apply.py:refresh()` 先调用 `sync_sec_identity_env()` 同步派生值，再由 `_rebuild_config()` 重建 `config.mcp` 并调用 `mcp_registry.follow_config()` 更新全局内置服务目录；
   - 各类型工作区计算机按以下生命周期时机生效：
     - **新建工作区电脑与通过「更改规格」重新创建的托管电脑**（Docker、Daytona、E2B）：在新建计算机或对已有电脑执行 **「更改规格（备份并更改规格）」** 重建实例时，由 `PTCSandbox._build_sandbox_env_vars()`（`ptc_sandbox.py:586`）读取后端最新进程环境注入 `FMP_API_KEY`、`SEC_USER_AGENT` 与 `EDGAR_IDENTITY`（先备份工作区文件、按当前服务器环境重建实例并恢复文件）；
     - **存量已创建的 Docker / Daytona / E2B 电脑**（`converges_env=False`）：普通停止再启动复用原实例及创建期环境变量（`docker.py:193`、`daytona_runtime.py:125`、`e2b_runtime.py:156`），换钥或清钥后存量沙箱继续持有旧值属于与当前 `.env` 模式一致的已知现状；需要让存量工作区切换至新密钥时，在「管理计算机」弹窗新建计算机或选择该电脑执行「更改规格」重新创建电脑；
     - **本机（`local`，与后端同系统账户运行的单机信任模式）与受信任 SSH 电脑**（`converges_env=True`、`sandbox.ssh.trusted_host=True`）：在下一次会话重连或启动时（`reconnect.py:144,314`，涵盖运行态重连与停止态启动分支）执行 `converge_env()` 更新 `env.{json,sh}`，并在环境变更时以 `replace=True` 重启内置 MCP `supervisor` 守护进程以加载新值；
     - **声明了 `sandbox.platform_secrets` 托管机密的云部署与未授信 SSH 自有机器**：当 `agent_config.yaml` 显式配置 `sandbox.platform_secrets` 时，绑定凭据按云端托管 Secret 占位符挂载（`ptc_sandbox.py:522` 跳过普通明文环境注入），继续沿用部署运维配置与后端启动对账注册流程更新；默认未授信 SSH 自有机器（`sandbox.ssh.trusted_host=False`）保持零部署级环境变量下发。
2. **界面说明与「管理计算机」准确操作入口**：
   - 在「公开金融市场与 SEC 合规身份」卡片展示说明：**「保存后在后端立即生效；新建或重新创建的工作区电脑使用新密钥（存量 Docker 与云端电脑保留创建时的环境配置，普通停止再启动沿用原实例，可通过「管理计算机 → 更改规格」备份并重新创建电脑，或直接新建计算机；本机与受信任 SSH 电脑在下一次重连时自动同步）」**，并放置 **「管理计算机」** 操作入口链接，点击调用前端已挂载的 `openComputersPanel({ view: 'list' })`（由设置页 `ComputersDialogHost` 原地打开 `ComputersDialog` 计算机列表，支持直接点击「添加计算机」新建电脑或进入目标电脑点击「更改规格」重新创建电脑）。
   - 原 r9/r10 讨论的「FMP 服务端代理 + 沙箱专用短时令牌 + `.deployment_env.json` 运行中下发 + 内置 MCP 子进程热轮换」整体归档至文末 **§9「附录：后续可选增强（不在第 2 批范围）」**。

---

### 2.5 凭据就绪判定接口、三态布尔求值与第 1 批飞书 Vault 规则（及与个人连接设计的边界）

1. **部署级凭据对外读取与就绪判定接口（基于 §2.3 唯一读取契约）**：
   - `google_oauth_ready()`：调用 `get_credential_group("google_oauth")` 核验 `ready=True`，并调用 `google_redirect_uri_eligible(PUBLIC_APP_URL)` 校验由个人连接设计回调路由常量拼装出的 Google 回调地址合规；
   - `feishu_app_ready()`：调用 `get_credential_group("feishu_app")`（异步消费链路调用 `resolve_credential_group("feishu_app")` / `resolve_feishu_app_credentials()`）校验飞书企业自建应用成对凭据就绪；
   - `get_credential_group("feishu_event")`（及薄包装 `get_feishu_event_credentials()`）：按 `env > saved > unset` 从同一 `revision` 快照返回 `"feishu_event"` 组内的飞书事件订阅加密密钥 `DALTON_FEISHU_ENCRYPT_KEY` 与验证令牌 `DALTON_FEISHU_VERIFICATION_TOKEN`；
   - **三态布尔求值与消息渠道能力开关校验**：网页关闭任何 `DALTON_CAP_*` 能力开关时写入显式字符串 `"false"`（点击「恢复默认」删行），`effective_capabilities()` 按第 1 优先级解析显式 `"false"` 并置为关闭（高于兼容环境变量、YAML 与形态默认值）；`CHANNEL_FEISHU` 与 `CHANNEL_DISCORD` 在 `effective_capabilities()` 中保持纯开关加父能力 `CHANNEL_GATEWAY` 求值（保留未配凭据时 `POST .../feishu-credentials` 返回 `503` 与 Discord 频道校验返回 `reason="no_token"` 的现有契约），改为在 `store.py` 网页显式写入 `"true"` 时校验对应凭据已就绪。
2. **飞书凭据来源演进（第 1 批 Vault 只读回退 → 第 3 批 `d068` 迁移收敛）**：
   - **第 1–2 批规则（已上线）**：`feishu_app` 按 `env > saved > vault_readonly / vault_error > unset` 取值，对 `user_vault_secrets` 保持纯只读，命中 Vault 时锁定网页飞书应用双键写入，事件验签双键独立可写；
   - **第 3 批定稿规则**：迁移 `d068` 将主管理员 Vault 中成对合法的 `DALTON_FEISHU_APP_ID / SECRET` 一次性幂等迁入 `deployment_settings`（保留原 Vault 行支持无损回退），`report_delivery.py:642` 改为调用 `resolve_feishu_app_credentials()`，随后移除 `vault_readonly` / `vault_error` 回退分支与写锁，`feishu_app` 收敛为标准 `env > saved > unset`；前端在修改既有 `DALTON_FEISHU_APP_ID` 时弹窗提示重启网关与成员重绑飞书账号。
3. **与个人连接设计的职责边界交叉引用**：
   - 成员 OAuth 授权发起与回调路由定义、服务端一次性 `state` 状态表与免 `Bearer`（持有者令牌认证头）原子核销、按认证模式（`local` / `supabase`）检查原登录会话有效性、回调查询参数在 Caddy（边缘反向代理服务器）/ Uvicorn / 请求追踪中的脱敏、个人令牌加密存储与续期、以及个人连接器能力开关名称、默认值、成员「设置 → 外部集成」入口卡片与交付批次，统一见个人连接设计文档 `docs/dalton/features/google-workspace-official.md` 对应章节。

---

## 3. 安全边界与审计设计

**本节结论**：部署级凭据接口仅在「可验证的网页登录会话 + 管理员角色」下实行 Fail-Closed（异常即拒绝）实时鉴权，对服务令牌与核心版免密回退身份一律返回 `403`，全链路响应（含校验错误与探测结果）与日志统一脱敏，服务端专属密钥与专用飞书应用凭据经环境变量及 Vault 文件三层机制与工作区沙箱隔离，每次实质变更在单连接单事务内递增独立修订号并写入仅追加审计表。

### 3.1 专用网页会话管理员鉴权与并发控制

1. **保持免登录向导关闭，挂载专用会话鉴权路由**：
   - 上游 `/api/v1/setup/*` 保持关闭；
   - 在 `src/dalton/deployment_credentials/auth.py` 实现专用 FastAPI 依赖 `AdminSessionUserId = Annotated[str, Depends(require_deployment_admin_session)]`，守卫 `src/dalton/deployment_credentials/router.py` 下的三个端点：
     - `GET /api/v1/dalton/deployment-settings`：按当前部署形态（`resolve_profile()`）从单快照读取并返回已开放批次的分组字段元数据、各键状态（`configured`、`source`、`readonly`、`updated_at`）、当前 `revision`、非机密项生效值、由个人连接设计路由常量动态拼装的标准 OAuth 回调地址及 Google 回调合规状态（`google_redirect_uri_eligible` 与原因码）；
     - `PUT /api/v1/dalton/deployment-settings`：按白名单与 `credential_group` 整组保存、写入显式 `"false"` 或删除配置行，校验乐观锁字段 `expected_revision`（冲突返回 `409 revision_conflict`），事务提交成功后返回最新 `revision` 及 `pending_apply` 状态；
     - `POST /api/v1/dalton/deployment-settings/test`：对指定凭据组或单个密钥执行真实端点探测（与 `GET`、`PUT`、目录投影及存储校验共用同一 `DEFAULT_MAX_BATCH` 开放批次常量，执行一致的 `AdminSessionUserId` 会话鉴权、`batch <= DEFAULT_MAX_BATCH` 门禁与 `resolve_profile()` 形态可见性校验；支持测试待保存整组草稿值，或在核验 `expected_revision` 一致的前提下测试库内已存密文）。
2. **`require_deployment_admin_session` 强校验（仅接受可验证的网页登录会话管理员，对齐 AD5）**：
   - **拒绝服务令牌与非网页会话凭据**：凡请求头携带 `X-Service-Token`，或身份来源属于非网页会话（例如内部服务代理调用、计算机 `la` CLI 令牌 `lac1_*`、外部 OAuth 资源令牌、系统内置账号与团队凭据持有人虚拟账号），直接返回 `403 Forbidden`（错误码 `session_auth_required`）；
   - **拒绝核心版免密回退模式（`DALTON_AUTH_MODE=oss`）**：由于普通容器编排未配置 `LANGALPHA_OWNER_SECRET` 时 `owner_requests` 无法从网络层区分宿主机浏览器与共享网络的工作区沙箱，凡 `get_dalton_auth_mode() == "oss"` 的免密回退身份一律直接返回 `403 Forbidden`（错误码 `login_mode_required`），彻底阻断工作区沙箱匿名访问凭据管理接口；
   - **`DALTON_AUTH_MODE=local`（独立核心版标准登录模式）**：校验本地 `HS256`（基于 SHA-256 的对称签名算法）JWT 访问令牌并核验 PostgreSQL `dalton_local_sessions` 会话处于活跃未吊销态，随后调用 `await require_catalog_admin_async(user_id)` 实时查询 `dalton_user_roles` 核验 `tier == 'admin'`（普通成员返回 `403`，数据库异常返回 `503`）；
   - **`DALTON_AUTH_MODE=supabase`（Everflow 生产登录模式）**：校验已验签 Supabase 会话 JWT 与数据库成员名册，并调用 `await require_catalog_admin_async(user_id)` 实时核验 `dalton_user_roles.tier == 'admin'`（普通成员与外部访客返回 `403`）。
3. **单连接事务锁与乐观并发校验**：
   - `PUT` 在同一数据库连接事务内先获取 `pg_advisory_xact_lock(hashtext('dalton_deployment_settings'))`，再对 `dalton_deployment_settings_meta` 加行锁核对 `expected_revision`，串行完成整组校验、逐键加密写入 / 删行、`revision` 递增与审计追加。

### 3.2 全响应与日志统一脱敏、工作区沙箱三层隔离与真实凭据探测

1. **全响应（成功返回、4xx/5xx 校验失败、`/test` 结果）与服务端日志零回显脱敏**：
   - 对所有 `secret=True` 的字段（含 `DALTON_GOOGLE_OAUTH_CLIENT_SECRET`、`DALTON_FEISHU_APP_SECRET`、`DALTON_FEISHU_ENCRYPT_KEY`、`DALTON_FEISHU_VERIFICATION_TOKEN` 等），`GET` 与 `PUT` 成功响应仅返回 `{ "name": "...", "configured": true, "source": "saved", "readonly": false, "updated_at": "..." }`（零明文、零首尾掩码）；
   - **校验失败错误体脱敏**：为管理路由注册专用请求体校验与异常转换——将 Pydantic（Python 数据结构校验库）默认 `422` 中的原始 `input` 值剥离，统一转换为仅含 `{ "code": "validation_error", "errors": [{ "setting_name": "...", "reason": "value_too_long | non_printable | incomplete_credential_group | unknown_setting" }] }` 的枚举结构，确保所有 400 / 409 / 422 / 500 响应仅输出字段名与错误码；
   - **探测请求与日志脱敏**：探测请求仅通过请求头或受控表单体发送凭据，异常日志仅记录 `setting_name` 与 `type(exc).__name__`，并将全部新增服务端密钥与飞书事件验签双键接入 `src/server/utils/secret_redactor.py` 与 `redact_managed_tokens()`（成员 OAuth 回调查询参数在边缘代理、Uvicorn 访问日志及请求追踪中的脱敏规则统一见 `docs/dalton/features/google-workspace-official.md`）。
2. **服务端专属密钥及专用飞书应用凭据与工作区沙箱三层隔离**：
   - **第一道防线（纯服务端专属密钥按目标键名与源变量名双检拒载）**：在 `src/dalton/settings.py` 定义纯服务端专属密钥名集合 `SERVER_ONLY_CREDENTIAL_ENV_NAMES`（包含 `INTERNAL_SERVICE_TOKEN`、`DALTON_BRIDGE_ADMIN_TOKEN`、`DALTON_GOOGLE_OAUTH_CLIENT_SECRET`、`DALTON_FEISHU_APP_SECRET`、`DALTON_FEISHU_ENCRYPT_KEY`、`DALTON_FEISHU_VERIFICATION_TOKEN`、`TAVILY_API_KEY`、`SERPER_API_KEY`、`EXA_API_KEY`、`BOCHA_API_KEY`、`PARALLEL_API_KEY`、`FIRECRAWL_API_KEY` 及全部 `FIRECRAWL_API_KEY_2…N` 池键、`DAYTONA_API_KEY`、`E2B_API_KEY`、`DALTON_DISCORD_BOT_TOKEN`、第 4 批全部 22 项 LLM 供应商密钥、`DALTON_EMBEDDING_API_KEY`、`DALTON_WHISPER_API_KEY`、`GOOGLE_API_KEY`、`AUTOMATION_WEBHOOK_SECRET`、`PLUGIN_MARKETPLACE_TOKEN`、`APNS_PRIVATE_KEY`、`SENTRY_DSN`、`LANGSMITH_API_KEY`、`BYOK_ENCRYPTION_KEY`、`JWT_SIGNING_SECRET`、`BOOTSTRAP_SETUP_TOKEN`），由 `src/ptc_agent/core/sandbox/ptc_sandbox.py:_deployment_env_vars`（同时检查目标键名 `key` 与 `${VAR}` 引用的源变量名 `var_name`）、`sanitize_sandbox_env_vars` 与 `platform_secrets.py:resolve_platform_secrets` 隔离于工作区沙箱环境变量及云端托管 Secret 之外；`FMP_API_KEY` 保持现有 `plugins/langalpha_market_data/mcp.json` 声明与沙箱注入行为，其沙箱内可见性及按值过滤范围与今天 `.env` 配置完全一致；
   - **第二道防线（纯服务端密钥按高熵值子串擦除与日志输出脱敏）**：将纯服务端敏感部署凭据集合 `DEPLOYMENT_SECRET_ENV_NAMES`（覆盖第 1 批密钥、5 类搜索密钥、全部 `FIRECRAWL_API_KEY*` 槽位、`DAYTONA_API_KEY`、`E2B_API_KEY`、`PLUGIN_MARKETPLACE_TOKEN`、`APNS_PRIVATE_KEY`、第 3 批 `DALTON_DISCORD_BOT_TOKEN`、第 4 批 22 项 LLM 密钥、`DALTON_EMBEDDING_API_KEY`、`DALTON_WHISPER_API_KEY` 与 `GOOGLE_API_KEY`）及 `SERVER_ONLY_CREDENTIAL_ENV_NAMES` 中长度 `>= 16` 的高熵值纳入 `active_deployment_secret_values()` 与 `managed_secret_token_values()`，同步驱动 `sanitize_sandbox_env_vars()`、`sanitize_mcp_client_config_server()`、`redact_deployment_secrets()`、`secret_redactor.py`、`LeakDetectionMiddleware` 与宿主日志 `redact_managed_tokens()`；`FMP_API_KEY` 留在上述脱敏集合之外，维持沙箱内置行情 MCP 服务与当前 `.env` 模式一致的运行表现；
   - **第三道防线（沙箱 Vault 文件同步链路前置剔除 + 存量已运行与待启动沙箱一次性在线清理）**：针对主管理员 `user_vault_secrets` 存有专用飞书应用凭据及存量沙箱已落盘旧 Vault 文件的场景，定义专用剔除键集合 `SANDBOX_EXCLUDED_FEISHU_VAULT_KEYS = frozenset({"DALTON_FEISHU_APP_ID", "DALTON_FEISHU_APP_SECRET", "DALTON_FEISHU_ENCRYPT_KEY", "DALTON_FEISHU_VERIFICATION_TOKEN"})`，在工作区计算机 Vault 文件分发入口 `src/server/services/computer_manager/_mcp.py`（`_vault_snapshot`、`_settle_vault`、`push_user_vault`）与沙箱落盘处 `src/ptc_agent/core/sandbox/assets.py`（`_vault_is_behind`、`_publish_changed_vault`）统一调用 `strip_sandbox_excluded_vault_secrets(secrets)` 过滤，并在 `src/dalton/deployment_credentials/sandbox_scrub.py` 实现存量沙箱在线清理器 `SandboxFeishuVaultScrubber`，完整覆盖四类场景：
     1. **首次创建工作区沙箱**：`_provisioning.py:_sync_project_assets(reusing_sandbox=False)` 仅将剔除专用飞书键后的普通用户密钥写入沙箱（剔除后为空时跳过创建 `vault_secrets` 文件）；
     2. **已有存量沙箱重同步**：会话获取或配置版本变更触发 `reusing_sandbox=True` 资产同步时，`_vault_is_behind()` 比对沙箱磁盘现有文件 SHA-256（256 位安全散列算法）摘要与剔除专用飞书键后的目标内容摘要，检测到旧文件含专用飞书键时立即由 `_publish_changed_vault()` 覆写清理（剔除后为空时执行 `rm -f` 删除磁盘文件）；
     3. **Vault 在线更新推送**：网页增改删 Vault 密钥触发 `vault_invalidation.py` 的 `push_user_vault()` 与跨工作进程配置版本递增重同步时，均经同一过滤函数前置剔除专用飞书键；
     4. **存量已运行与下次启动沙箱的一次性在线清理（上线自动触发、失败重试并记录完成状态）**：
        - **已运行沙箱上线即刻在线清理**：后端完成 `WorkspaceManager` 初始化后（挂载于 `src/server/app/setup.py`），启动后台清理协程 `SandboxFeishuVaultScrubber` 立即扫描 `computers WHERE status = 'running' AND provider_ref IS NOT NULL` 且尚未在 `dalton_sandbox_feishu_vault_scrub` 表中对当前 `(computer_id, provider_ref)` 记录 `status = 'cleaned'` 的计算机；对每台计算机通过 `try_session_lock(computer_advisory_key(computer_id))` 获取单机咨询锁，调用 `provider.get(provider_ref)` 直接连接运行中沙箱（保持容器进程与空闲停机计时原状，若本工作进程持有缓存 `Session` 则同步加锁更新 `sandbox.vault_secrets`），读取磁盘 `SandboxLayout.for_root(c.root_dir).vault_secrets`（`_internal/.vault_secrets.json`）并移除全部 `SANDBOX_EXCLUDED_FEISHU_VAULT_KEYS`——剩余普通密钥非空时写入同目录临时文件后 `mv -f` 原子替换目标文件，剩余为空时执行 `rm -f` 删除目标文件；回读校验磁盘文件确认专用飞书键已清除后，将 `(computer_id, provider_ref, status='cleaned', cleaned_at=NOW())` 写入 `dalton_sandbox_feishu_vault_scrub`；若连接或文件操作发生异常，递增 `attempt_count`、记录 `status='failed'` 与脱敏异常类型 `type(exc).__name__`，按 30 秒周期（带随机抖动）自动循环重试直至全部完成；
        - **已停止沙箱下次启动即清理**：上线时处于 `stopped` 等非运行态的存量计算机记为 `deferred_stopped`；当该计算机后续任意时刻启动或重连就绪（`src/server/services/computer_manager/_lifecycle.py` 完成 `ensure_sandbox_ready()` 进入就绪阶段时，独立于 `mcp_changed` 或 `skills_changed` 条件），只要当前 `(computer_id, provider_ref)` 尚未记录 `cleaned`，立即执行同一磁盘 Vault 文件过滤覆写/`rm -f` 删除与回读校验并标记 `status='cleaned'`，若启动阶段清理瞬时失败则由后台 `SandboxFeishuVaultScrubber` 周期重试兜底收敛；
     - **后端与网关读取飞书应用凭据的方式**：数据库层 `user_vault_secrets.get_user_secrets_decrypted()` 保持原样返回完整键值；后端与渠道网关兼容端点 `POST .../feishu-credentials` 统一经 `resolve_feishu_app_credentials()` 读取部署凭据（研报投递的飞书群成员核对由渠道网关 `POST /internal/feishu/chat-member` 完成，后端不取飞书应用凭据）（环境变量优先，其次为网页保存值），输出脱敏 `secret_redactor.py` / `LeakDetectionMiddleware` 维持既有行为。
3. **连通性探测防 SSRF（Server-Side Request Forgery，服务端请求伪造）并区分「网络连通」与「客户端凭据有效」**：
   - `POST /api/v1/dalton/deployment-settings/test` 固定官方目标主机（或服务器 `.env` 已锁定的授信地址）、`follow_redirects=False`、超时 `8s`，且全部密钥仅通过 HTTP 请求头传递；对网页可配置的仓库/归档地址 `PLUGIN_MARKETPLACE_URL` 统一要求纯净 `https://` 地址（`userinfo`、查询参数与片段均为空，日志仅记录解析后的主机名），并经 `src/dalton/network.py` 与 `src/server/utils/egress_guard.py:pin_public_url` 执行逐跳公网单播地址与 DNS（Domain Name System，域名系统）解析钉死校验，探测与实际运行请求共用同一校验函数。
   - 探测响应结构化返回 `{ "ok": bool, "network_reachable": bool, "credentials_valid": bool | null, "verdict": "valid" | "invalid_credentials" | "network_error" | "rate_limited" | "format_invalid", "detail_code": str }`：
     - **Google OAuth 客户端探测（`google_oauth`）**：直接请求 Google 官方令牌端点 `POST https://oauth2.googleapis.com/token`（携带 `DALTON_GOOGLE_OAUTH_CLIENT_ID`、`DALTON_GOOGLE_OAUTH_CLIENT_SECRET`、`grant_type=authorization_code`、固定探测假授权码 `code=dalton_probe_invalid_code` 及由 `PUBLIC_APP_URL` 拼接个人连接设计回调路由常量生成的标准回调地址，代替无鉴权的公开 OIDC〔基于 OAuth 2.0 的身份认证协议〕发现端点）：
       - 连接超时、DNS 失败或 TLS 错误 → `ok=False, network_reachable=False, credentials_valid=None, verdict="network_error"`；
       - 返回 `401` 或响应 `error` 为 `"invalid_client"` / `"unauthorized_client"` → 网络已达但客户端凭据无效 → `ok=False, network_reachable=True, credentials_valid=False, verdict="invalid_credentials"`；
       - 返回 `400` 且 `error == "invalid_grant"` → Google 已核验通过客户端 ID 与密钥并拒绝探测假授权码 → `ok=True, network_reachable=True, credentials_valid=True, verdict="valid"`。
     - **飞书应用探测（`feishu_app`）**：`POST https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal` 换取企业自建应用令牌：网络异常归为 `network_error`；HTTP 可达且 `code == 0` 时立即丢弃响应体中的真实 `tenant_access_token`（飞书企业自建应用租户访问令牌，仅保留校验通过结论，零缓存、零入日志）并归为 `valid`；区分飞书 `10003`（请求参数错误，`detail_code="feishu_invalid_param"`）、`10014`（应用状态不可用，`detail_code="feishu_app_unavailable"`）与应用密钥错误码，统一归为 `network_reachable=True, credentials_valid=False, verdict="invalid_credentials"` 并返回对应 `detail_code`。
     - **第 2 批 10 类数据源、搜索抓取、云沙箱与插件市场探测（复用上游 `src/server/services/setup_settings/key_test.py` 9 类端点/请求头规格并在 `probes.py` 补齐响应体判定 + 新增同修订 `plugin_marketplace` 1 类）**：
       - **统一权限核验与已存密文修订围栏**：探测接口同步核对当前管理员会话、目标字段所属 `batch <= DEFAULT_MAX_BATCH` 与当前部署形态 `spec.profiles`；当探测对象命中数据库已保存密文（`source == "saved"`，含按槽号探测 `firecrawl_keys` 或未传草稿值的多键组）时，请求体携带页面当前 `expected_revision`，后端在单次 `read_settings_snapshot()` 读取中核对 `expected_revision == current_revision`（并发写入或槽位重排导致修订号不一致时返回 `409 revision_conflict` 与最新 `current_revision`）；
       - **复用 `key_test.py:_PROBES` 端点规格并增强响应体判定的 9 类官方探测（统一映射至五态 `verdict`）**：由于上游 `key_test.py:try_key()` 仅返回 HTTP 状态码分类，Dalton 在 `key_test.py` 导出只读探测规格并在 `src/dalton/deployment_credentials/probes.py` 统一执行请求与响应体核验：
         1. **FMP 行情密钥（`fmp`）**：`GET https://financialmodelingprep.com/stable/profile?symbol=AAPL`（请求头 `apikey: <key>`），HTTP `200` 且解析响应 JSON（JavaScript Object Notation，轻量级数据交换格式）为非空列表（识别并拦截 `200 + {"Error Message": "Limit Reach..."}` 或空数组 `[]`）判 `valid`，`401/403` 或无效响应判 `invalid_credentials`，`402/429` 或 `"Limit Reach"` 判 `rate_limited`；
         2. **5 家网页搜索引擎密钥**：`tavily`（`POST https://api.tavily.com/search`，`Authorization: Bearer <key>`）、`serper`（`POST https://google.serper.dev/search`，`X-API-KEY: <key>`）、`exa`（`POST https://api.exa.ai/search`，`x-api-key: <key>`）、`bocha`（`POST https://api.bochaai.com/v1/web-search`，`Authorization: Bearer <key>`，显式解析响应 JSON 校验 `code == 200`，业务错误码映射至 `invalid_credentials` 或 `rate_limited`）、`parallel`（`POST https://api.parallel.ai/v1/search`，`x-api-key: <key>`）；
         3. **Firecrawl 密钥池逐槽探测（`firecrawl_keys`）**：支持传入待保存单槽草稿密钥，或携带 `slot` + `expected_revision` 测试当前版本第 `slot` 槽已存密钥（`source="env"` 时支持探测全部连续槽位，含 `> 16` 槽），请求 `POST <_firecrawl_base()>/v2/map`（目标根地址仅读取服务器 `.env` 的 `FIRECRAWL_BASE_URL` 或默认 `https://api.firecrawl.dev`；请求头 `Authorization: Bearer <slot_key>`，请求体 `{"url": "https://example.com", "limit": 1}`），HTTP `<300` 判 `valid`，`401/403` 判 `invalid_credentials`，`402/429` 判 `rate_limited`；
         4. **云端沙箱平台密钥（`daytona` / `e2b`）**：复用 `key_test.py` 规格请求 `GET https://app.daytona.io/api/sandbox?limit=1`（或 `daytona.base_url`，`Authorization: Bearer <key>`）与 `GET https://api.e2b.app/sandboxes?limit=1`（或服务器 `.env` 固定的 `e2b.api_url` / `e2b.domain`，`X-API-Key: <key>`），HTTP `<300` 判 `valid`；
       - **新增第 10 类 — 外部插件市场目录（`plugin_marketplace`）**：单次捕获同一修订的 `(revision, url, token)` 快照（校验纯净 `https://` 且无 `userinfo`、无查询参数、无片段标识；草稿修改已存令牌的 URL 时同样校验重填令牌规则），与运行期 `src/server/services/plugins/fetch.py` 共用 `normalize_forge_url()` 与 `pin_public_url()` 校验，异常日志仅记录解析后的主机名；若配置了 `token` 且同快照的 `url` 位于 `https://github.com/<owner>/<repo>`，仅在首跳向该仓库对应的官方 `GET https://api.github.com/repos/<owner>/<repo>/commits/<ref>?per_page=1` 发送 `Authorization: Bearer <token>` 核验仓库可读，公开无令牌仓库或归档经 `pin_public_url` 对首跳归档地址发起受限请求，HTTP `200/302` 判 `valid`，`401/403/404` 判 `invalid_credentials`；
     - **第 3 批 Discord 机器人探测（`discord_bot`）**：请求官方鉴权端点 `GET https://discord.com/api/v10/oauth2/applications/@me`（请求头 `Authorization: Bot <token>`，`follow_redirects=False`，超时 `8s`）：网络异常归为 `network_error`；`401/403` 归为 `invalid_credentials`；`429` 归为 `rate_limited`；`200` 时解析响应 `id`，若同时填写了 `DALTON_DISCORD_APPLICATION_ID` 则核验 `str(payload.get("id")) == application_id`（一致归为 `valid`，不一致归为 `invalid_credentials` 并返回 `detail_code="discord_app_id_mismatch"`；未填 `APPLICATION_ID` 时 `200` 直接判 `valid`）。
     - **第 4 批模型供应商、向量嵌入与 Whisper 转写探测（`llm_provider`、`embedding`、`whisper_asr`）**：① `llm_provider` 复用 `src/dalton/services/provider_status.py` 与 `providers.json` 官方模型列表或最小鉴权端点（对 `openai_llm` / `anthropic_llm` 同步核验自定义 `BASE_URL` 满足 `egress_policy.py`）；② `embedding` 按同修订快照调用 `resolve_embedding_config()` 发起单条短文本嵌入核验；③ `whisper_asr`（`CORE` 形态）经 `egress_policy.py` 校验端点后请求 `{base}/models`（开启免鉴权时省略认证头，仅主机为 `api.openai.com` 时回退 `OPENAI_API_KEY`），统一设置 `follow_redirects=False`、超时 `8s` 并映射至五态 `verdict`。

### 3.3 版本元数据、仅追加审计与存量沙箱清理状态表设计（迁移 `d0XX_deployment_settings_audit.py`）

新增迁移（编号用合入时 Dalton 迁移链的下一个空号，`d056`、`d057` 已被观察名单与研究总监 AD5 占用，`d058` 起；`down_revision` 接合入时的实际链头） `src/dalton/migrations/versions/d0XX_deployment_settings_audit.py`（保持上游 `deployment_settings` 逐键表原样不动），建立以下三张表与防篡改触发器：

1. **单行修订状态表 `dalton_deployment_settings_meta`**：
   - `singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton)`
   - `revision BIGINT NOT NULL DEFAULT 0`（每次发生实质键值变更的事务递增 `+1`，供成组一致性读取、管理员保存乐观锁、网关热重连与转写容器轮询共用）
   - `updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`
   - `updated_by TEXT NULL`
   - 迁移内执行 `INSERT INTO dalton_deployment_settings_meta (singleton, revision) VALUES (TRUE, 0) ON CONFLICT DO NOTHING` 初始化。

2. **仅追加不可变审计表 `dalton_deployment_settings_audit`**（挂载语句级 `BEFORE UPDATE OR DELETE OR TRUNCATE ... FOR EACH STATEMENT`〔`TRUNCATE` 为清空整表数据语句〕数据库触发器直接抛出异常，即使初始化与运行期共用同一数据库所有者角色也强制只追加记录）：

| 列名 | 类型与约束 | 用途说明 |
|---|---|---|
| `audit_id` | `BIGSERIAL PRIMARY KEY` | 严格递增审计流水主键 |
| `revision` | `BIGINT NOT NULL` | 对应本次事务提交后的 `dalton_deployment_settings_meta.revision` 版本号 |
| `actor_user_id` | `TEXT NOT NULL` | 执行变更的管理员真实会话 `user_id` |
| `setting_name` | `TEXT NOT NULL` | 被变更的环境变量名（如 `DALTON_GOOGLE_OAUTH_CLIENT_SECRET`） |
| `action` | `TEXT NOT NULL CHECK (action IN ('set', 'rotate', 'clear'))` | 首次写入 `set`、覆盖轮换 `rotate`（含布尔切换 `"true"`/`"false"`）、恢复默认或删行清除 `clear` |
| `previous_source` | `TEXT NOT NULL CHECK (previous_source IN ('unset', 'saved'))` | 变更前状态（`unset` / `saved`） |
| `value_fingerprint` | `TEXT NULL` | 密文项存 `HMAC-SHA256(BYOK_ENCRYPTION_KEY, plaintext)[:12]`（前 12 位十六进制指纹，删行清除时为 `NULL`）；非机密配置项存变更后文本摘要（截断至 200 字符），核查密钥轮换且零明文落盘 |
| `client_ip` | `TEXT NULL` | 经受信任反代跳数解析出的管理员请求来源 IP（网际网络地址） |
| `created_at` | `TIMESTAMPTZ NOT NULL DEFAULT NOW()` | 变更发生精确时间戳（建 `(setting_name, created_at DESC)` 与 `(revision)` 索引） |

3. **存量沙箱飞书 Vault 密钥在线清理状态表 `dalton_sandbox_feishu_vault_scrub`**：
   - `computer_id UUID PRIMARY KEY`（关联 `computers.computer_id`）
   - `provider_ref TEXT NULL`（完成清理时对应的沙箱实例标识，沙箱重建后按新标识重新核验）
   - `status TEXT NOT NULL CHECK (status IN ('pending', 'deferred_stopped', 'failed', 'cleaned'))`
   - `attempt_count INTEGER NOT NULL DEFAULT 0`（累计执行与失败重试次数）
   - `last_error TEXT NULL`（最近一次失败的异常类型名，零密钥内容）
   - `cleaned_at TIMESTAMPTZ NULL`（磁盘 Vault 文件确认清除专用飞书键的完成时间）
   - `updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`

### 3.4 四类凭据体系的边界对比（与个人 BYOK 及个人连接设计的区分）

| 对比维度 | **① 部署级集成凭据（本文方案）** | **② 团队共享模型凭据与目录变体密钥** | **③ 个人 BYOK 与个人 Vault 保险箱** | **④ 个人外部连接器 OAuth 令牌（个人连接设计）** |
|---|---|---|---|---|
| **典型代表** | `DALTON_GOOGLE_OAUTH_CLIENT_ID / SECRET`、`DALTON_FEISHU_APP_ID / SECRET`、`DALTON_FEISHU_ENCRYPT_KEY / VERIFICATION_TOKEN`、`DALTON_DISCORD_BOT_TOKEN`、`SEC_USER_AGENT`、`FMP_API_KEY`、`TAVILY_API_KEY` | 团队共用的 OpenAI / Anthropic / 自定义模型供应商 API Key | 成员个人模型 API Key、个人自定义 MCP 服务器密钥 | 成员在个人连接器完成授权后获得的个人令牌 |
| **配置与持有人** | 部署管理员（可验证登录会话下全实例统一配置） | 团队管理员（绑定于 `dalton_credential_holder`） | 单个用户本人（仅本人会话可用） | 单个用户本人（代表该成员个人连接器身份） |
| **网页入口** | **设置 → 团队管理 → 集成凭据** | **设置 → 团队管理 → 模型与供应商** | **设置 → 模型与额度 / 个人凭据** | **设置 → 外部集成（由个人连接设计定义）** |
| **数据库表** | `deployment_settings`（逐键密文行）+ `dalton_deployment_settings_meta` + `dalton_deployment_settings_audit` | `user_api_keys`（持有人行）+ `dalton_catalog_provider_credentials` | `user_api_keys`（个人行）+ `user_vault_secrets` | 由 `docs/dalton/features/google-workspace-official.md` 定义 |
| **相互依赖关系** | **是第 ④ 类的前置底座**：管理员先在 ① 配妥成对客户端凭据与事件验签凭据并启用个人连接设计定义的能力开关，成员即可在 ④ 完成个人授权 | 在团队共享开启时优先服务全员对话；① 中的 B6 厂商密钥仅作无用户上下文系统任务与全局兜底 | 个人 BYOK 在成员主动开启个人覆盖时优先于 ② 与 ① | 个人连接模块统一调用本文 §2.3 的 `get_credential_group()` / `resolve_credential_group()` 读取 `"google_oauth"`、`"feishu_app"` 与 `"feishu_event"` 唯一来源部署级凭据；成员 OAuth 回调、`state` 核销、会话检查、回调日志脱敏及个人令牌存储与刷新全流程见 `docs/dalton/features/google-workspace-official.md` |

---

## 4. 独立核心版新装体验与帮助站文档方案

**本节结论**：独立核心版新装明确区分 **「标准登录部署路径（`DALTON_AUTH_MODE=local`）」** 与 **「本机回环免密评估路径（`DALTON_AUTH_MODE=oss`）」**——标准登录路径零手改 `.env` 即可在第 1 批通过网页完成从空库 `/setup/admin` 管理员自举、模型配置、部署级凭据填写到普通成员个人连接器授权的完整闭环（启用 Google 授权须满足公网可达回调域名或 Google 允许的回环地址条件）；回环免密评估路径专供单机快速体验对话，点击侧栏「集成凭据」或访问直达链接直接展示启用登录模式提示页。

### 4.1 标准登录部署路径与本机回环评估路径操作流程

```mermaid
sequenceDiagram
    actor Admin as 部署管理员（客户）
    participant CLI as 服务器终端 (init.sh / Docker Compose)
    participant Web as 浏览器管理界面
    participant API as 后端服务 & PostgreSQL
    actor Member as 团队普通成员

    Admin->>CLI: 1. bash scripts/standalone/init.sh --domain research.example.com --tls-mode auto
    Note over CLI: 写入 DALTON_AUTH_MODE=local，自动生成 DB_PASSWORD / REDIS_PASSWORD /<br/>BYOK_ENCRYPTION_KEY / JWT_SIGNING_SECRET / BOOTSTRAP_SETUP_TOKEN 写入 .env（0600）<br/>并自动构建 langalpha-sandbox:latest 沙箱镜像
    Admin->>CLI: 2. 直接执行 init.sh 末尾打印的 Compose build 与 up -d 命令
    Note over CLI,API: 按目录项目名与 TLS 叠加文件拉起服务栈，migrate 容器推进双迁移链至最新 head（含 148 与 d0XX）
    Admin->>Web: 3. 打开 https://research.example.com/setup/admin
    Web->>API: 输入一次性 BOOTSTRAP_SETUP_TOKEN，创建首个管理员账号并建立可验证本地登录会话
    Admin->>Web: 4. 进入 /setup/model 首次模型引导页，填入首个团队模型 API Key
    Admin->>Web: 5. 进入「设置 → 团队管理 → 集成凭据」
    Note over Web: 校验域名满足回调条件，由个人连接设计路由常量动态拼装展示回调地址供一键复制
    Admin->>API: 填入 Google OAuth 或飞书应用与事件验签凭据 → 点击「测试连通性」验证客户端有效 → 开启对应个人连接器开关（写 "true"）
    Note over API: 单事务整组加密落库 + 递增 revision + 写 d0XX 审计表 + 提交后 Redis 广播热生效
    Member->>Web: 6. 普通成员登录 → 按个人连接设计流程完成个人账号连接
```

#### 路径 A：标准登录部署流程（公网 HTTPS 或内网 TLS，`DALTON_AUTH_MODE=local`，完整支持网页凭据管理与多成员授权）

1. **生成基础设施配置与沙箱镜像（第 1 批同步更新脚本完成提示）**：
   - 公网域名自动证书模式：`bash scripts/standalone/init.sh --domain research.example.com --tls-mode auto`（内网主机名使用 `--tls-mode internal` 或 `--tls-mode custom`）。
   - **内网部署启用 Google 授权的前置条件**：Google OAuth 2.0 Web 客户端要求由 `PUBLIC_APP_URL` 拼接个人连接设计回调路由常量生成的 Google 回调地址具备公网可达性（授权成员浏览器可访问该回调地址，且后端容器可出站连接 `oauth2.googleapis.com`）并使用公共顶级域名后缀的 `https://` 域名（例如公网域名 `https://research.example.com`，或企业公网主域名下配置内网解析的子域 `https://dalton.corp.example.com` 搭配 `--tls-mode internal` / `custom`），或在本机单机登录调试时使用 Google 允许的回环地址（`http://localhost` / `http://127.0.0.1` 配合显式设置 `DALTON_AUTH_MODE=local`）。当内网部署使用裸 IP（如 `https://192.168.1.10`）或私有后缀主机名（如 `https://dalton.internal`）时，模型对话与飞书自建应用连接器照常可用，「集成凭据」页面在 Google 区域展示回调域名条件说明并置灰 Google 相关开关。
   - 脚本自动写入 `DALTON_AUTH_MODE=local`，生成数据库、缓存、MinIO、加密主密钥及一次性 `BOOTSTRAP_SETUP_TOKEN` 写入 `.env`（权限 `0600`），构建 `langalpha-sandbox:latest`，并在第 1 批更新末尾 `== Next Steps ==` 文案，引导管理员在完成初始管理员自举后前往网页「设置 → 团队管理 → 集成凭据」配置外部连接器凭据。
2. **构建应用镜像并拉起服务栈**：
   - 直接复制执行 `init.sh` 末尾打印的两条动态命令（脚本自动带入当前目录推导的 `-p <project_name>`、匹配的 IPv4/IPv6 TLS 叠加文件及 `env -u VITE_DALTON_AUTH`，确保项目名与 `<project_name>_sandbox` 沙箱网络一致）；
   - 一次性 `migrate` 容器自动将主库与 Dalton 迁移链推进至最新 `head`（含 `148_deployment_settings` 与 `d0XX_deployment_settings_audit`）。
3. **创建首个管理员并配妥首个模型（网页向导）**：
   - 浏览器访问站点，在 `/setup/admin` 输入 `BOOTSTRAP_SETUP_TOKEN` 创建管理员账号并建立本地登录会话，随后进入 `/setup/model` 填入至少 1 个团队模型密钥解锁对话。
4. **填写部署级集成凭据并开启能力（网页管理面板）**：
   - 管理员打开 **「设置 → 团队管理 → 集成凭据」**，一键复制页面基于个人连接设计路由常量生成的回调地址到 Google Cloud Console（满足公网可达域名或回环地址前置条件时）或飞书开放平台后台，填入 `DALTON_GOOGLE_OAUTH_CLIENT_ID / SECRET` 或 `DALTON_FEISHU_APP_ID / SECRET`（以及按需填写飞书事件验签 `DALTON_FEISHU_ENCRYPT_KEY / VERIFICATION_TOKEN`），点击「测试连通性」确认客户端凭据有效后保存，并开启个人连接设计定义的能力开关；普通成员登录后按 `docs/dalton/features/google-workspace-official.md` 规定的流程完成个人授权。
5. **备份与灾难恢复闭环**：
   - `deployment_settings`、`dalton_deployment_settings_meta` 与 `dalton_deployment_settings_audit` 随主 PostgreSQL 数据库由 `scripts/standalone/backup.sh` 与 `restore.sh` 自动备份与恢复（配合原 `.env` 的 `BYOK_ENCRYPTION_KEY` 解密）。

#### 路径 B：本机回环免密评估流程（`--domain localhost --tls-mode loopback`，`DALTON_AUTH_MODE=oss`）

- 执行 `bash scripts/standalone/init.sh --domain localhost --tls-mode loopback` 并运行脚本输出的构建与启动命令后，服务监听 `http://127.0.0.1:8088`，以单机免密模式直接进入对话体验（跳过仅 `local` 模式开放的 `/setup/admin`）。
- 按前端门禁分流与安全边界设计（§2.2、§3.1），免密回退模式下侧栏保留「设置 → 团队管理 → 集成凭据」入口且直达链接 `?tab=deploymentCredentials` 可直接打开，渲染纯静态 **「请先启用管理员登录模式（`DALTON_AUTH_MODE=local`）」** 提示页，指引评估用户使用合规域名重跑 `init.sh`（或按 `STANDALONE-DEPLOY.md` §4.1 在本机回环开启 `DALTON_AUTH_MODE=local`）切换至标准登录模式。

---

### 4.2 帮助站（`/help` 核心版与 Everflow 版）与运维文档方案

#### 门禁约束与精确放行规则
根据 `docs-site/src/integrations/profile-filter.mjs` 与 `tests/unit/dalton/test_b3_part2_content_coverage_share_docs.py`：
1. `docs-site/src/content/docs/everflow/*` 在 `DALTON_PROFILE=core` 构建时整目录排除，共用管理员指南放置在核心版保留目录 `docs-site/src/content/docs/get-started/admin-integrations.mdx`；
2. 飞书个人连接器作为核心版标准可选能力开放，`admin-integrations.mdx` 正文同时提供 **Google OAuth 客户端凭据** 与 **飞书自建应用及事件验签凭据** 的配置步骤；飞书消息机器人群聊、微信机器人以及 Everflow 第 1 批现网飞书应用凭据只读说明置于 `{/* DALTON_DOC:everflow */}...{/* /DALTON_DOC */}` 条件块内；
3. 在 `tests/unit/dalton/test_b3_part2_content_coverage_share_docs.py:722` 中，**仅针对 `get-started/admin-integrations.mdx` 放行飞书个人连接器相关的 `feishu|飞书` 词项**，对该文件继续严格拦截 `飞书文档|知识库|群聊绑定|机器人|weixin|微信|alphaengine|guidepoint|researchdata` 等专有词，其余核心版文档维持全量黑名单；同步刷新 Everflow 构建快照 `tests/unit/dalton/snapshots/everflow/docs_site_everflow_sha256.json`。

#### 文档交付物清单（第 1 批同步上线）

| 文档文件路径 | 目标读者与版本 | 编写内容要点 |
|---|---|---|
| `docs-site/src/content/docs/get-started/admin-integrations.mdx`（新增·第 1 批） | 核心版与 Everflow 管理员共用（挂载至 `docs-site/astro.config.mjs` 的「快速开始」侧栏） | 1. 网页管理项与 `.env` 基础设施项边界对照，以及标准登录模式要求说明；<br>2. Google Cloud Console 创建 Web OAuth 客户端的前置条件（回调地址须为公网可达且具备公共顶级域名后缀的 `https://` 域名，或本机回环 `http://localhost` / `http://127.0.0.1`；裸内网 IP 与 `.internal` 等私有后缀的替代配置方式）、复制页面回调地址、填入 `DALTON_GOOGLE_OAUTH_CLIENT_ID / SECRET` 并验证客户端有效的步骤；<br>3. 核心版新建飞书开放平台企业自建应用、复制页面回调地址、填入 `DALTON_FEISHU_APP_ID / SECRET` 及事件订阅 `DALTON_FEISHU_ENCRYPT_KEY / VERIFICATION_TOKEN` 的步骤；`DALTON_DOC:everflow` 条件块内说明第 1 批主管理员 Vault 飞书应用双键保持只读展示（标明「第 3 批迁移后可在此修改」，Vault 换钥重启网关照常生效），事件验签双键可在网页直接填写；<br>4. 凭据五态来源说明及三态开关（开 / 关 / 恢复默认）操作说明。 |
| `docs-site/src/content/docs/get-started/first-use.mdx`（第 1 批补充） | 核心版新用户与管理员 | 在首次登录引导章节内通过 `{/* DALTON_DOC:core */}...{/* /DALTON_DOC */}` 增加管理员提示框，指向 `/help/get-started/admin-integrations/` 配置部署级集成凭据。 |
| `docs-site/src/content/docs/everflow/settings-guide.mdx`（第 1 批更新） | Everflow 团队成员与管理员 | 在「团队管理」章节新增「集成凭据」小节，说明管理员配置部署级应用与验签凭据（含第 1 批现网飞书应用双键只读保护）与成员个人连接的分工。 |
| `scripts/standalone/{init,upgrade}.sh`、`docs/dalton/dev-guide/STANDALONE-DEPLOY.md` & `.env.core.example` | 部署运维工程师 | 第 1 批同步更新 `init.sh` 完成引导提示与 `STANDALONE-DEPLOY.md`（区分标准登录部署与回环试用路径，写明内网部署启用 Google OAuth 所需的公网域名后缀或回环回调条件，以及修改 `.env` 执行 `docker compose up -d` 重建容器）；第 2 批更新 `.env.core.example` 与 `init.sh`（新装省去默认写入 `SANDBOX_PROVIDER`、`BRAND_NAME`、`VITE_BRAND_NAME`、`DALTON_TIMEZONE` 与回环默认 `DALTON_INVITE_EMAIL_DOMAIN`，安装器生成的默认项统一附加来源注释 `# generated-by: dalton-init-default`），在 `upgrade.sh` 中默认仅自动释放携带该安装器来源标记的条目、原样保留无标记的运维配置与全部既有 `DALTON_INVITE_EMAIL_DOMAIN`，提供显式可选参数 `--unlock-web-settings` 供运维备份后自主解除历史默认项锁定（解锁前先保存 `0600` 权限的 `.env.pre-unlock` 快照并在升级中途失败回滚时由 `restore_pre_upgrade_files_and_images()` 自动恢复），同时在 `STANDALONE-DEPLOY.md` 写明网页保存 `FMP_API_KEY` / `SEC_USER_AGENT` 后通过新建计算机或「更改规格」重新创建电脑加载新密钥、第 4 批前静态构建传入 `VITE_BRAND_NAME` 的方式，以及升级完成后跨版本回退时从备份恢复已解锁 `.env` 项的操作步骤。 |

---

## 5. 分批实施路线图（第 1–3 批已上线 · 第 4 批与声明式归属调整可直接开发）

**本节结论**：全部部署级凭据网页化工作拆分为 **4 个批次**。**第 1 批（B1 现共 10 项，迁移 `d063` 首批上线 6 项凭据后补齐 4 项个人连接器能力开关）、第 2 批（B2–B4 共 49 项）与第 3 批（B5 共 19 项 + 飞书主管理员 Vault 迁移 `d068`，当前迁移链头 `d069`）已全部上线**；**第 4 批（B6 共 38 项 + D2/D3 前端公开配置 15 项 + §7 复核项 4–6）结合 12-02 声明式归属调整落地，零新增数据库迁移，按「先落地 b、d 类改造在途步骤 `4c'` → `4a` → `4b` → `4d` → `4e` → `4f` → 后置 `4g` 收口 c 类插件与搜索清单」7 个独立小步（每步约 1 小时、10 个文件以内）交付开发**。

### 第 1 批（已随迁移 d063 上线）：单源成组快照底座、可验证登录会话鉴权、Vault 换钥与沙箱隔离、B1 部署级凭据与新装闭环（当时交付 B1 首批 6 项凭据；后续补齐 4 项个人连接器能力开关，B1 现共 10 项）

- **核心功能范围**：
  1. 在 `scripts/dalton/check_hooks.sh` 注册 `deployment-credentials`，完成 `src/server/services/setup_settings/{__init__,catalog,apply}.py` 三处薄钩子及 `src/server/services/vault_invalidation.py` 联动（启用 `loads_saved_settings()`、保持 Dalton `autodetect=False`、在首次快照前合并 `KeySpec(name, group, provider)`、在 `_read_rows()` 接入 `REPEATABLE READ` 成组快照并仅在环境与数据库均无飞书应用凭据时通过严格主管理员查询读取 Vault——确认无主管理员或无成对凭据收成 `feishu_vault_pair=None`、查询或密文异常标为 `vault_error` 并锁定飞书应用双键写入——原子替换 `_active_snapshot`，并在专用飞书 Vault 密钥变更提交后同步触发 `refresh()` 与 `publish_changed()`）；
  2. 新增迁移 `src/dalton/migrations/versions/d0XX_deployment_settings_audit.py`（建立 `dalton_deployment_settings_meta`、挂载语句级 `BEFORE UPDATE OR DELETE OR TRUNCATE ... FOR EACH STATEMENT` 触发器的 `dalton_deployment_settings_audit`，以及存量沙箱飞书密钥清理状态表 `dalton_sandbox_feishu_vault_scrub`）；
  3. 实现 `src/dalton/deployment_credentials/{auth,catalog,snapshot,store,probes,redirect_uri,hooks,sandbox_scrub,router}.py`：`require_deployment_admin_session`（仅放行 `local` / `supabase` 可验证登录会话管理员，对 `X-Service-Token` 与 `oss` 免密回退身份返回 `403`）、开放当时第 1 批的 6 项部署级凭据（`"google_oauth"` 组 `DALTON_GOOGLE_OAUTH_CLIENT_ID / SECRET`、`"feishu_app"` 组 `DALTON_FEISHU_APP_ID / SECRET`、`"feishu_event"` 组 `DALTON_FEISHU_ENCRYPT_KEY / VERIFICATION_TOKEN`）并导入个人连接设计导出的能力开关常量与回调路由常量、导出对外唯一读取接口 `get_credential_group()` / `resolve_credential_group()`（返回 `CredentialGroupResult`）、单连接同事务整组写入与三态布尔（`"true"` / `"false"` / `DELETE` 删行）及乐观锁校验、提交后刷新容错返回已提交 `revision` 与 `pending_apply`、五态来源返回（`env` / `saved` / `vault_readonly` / `vault_error` / `unset`，其中 `"feishu_event"` 组在 `"feishu_app"` 处于 `vault_readonly` 下仍可写）、Google 回调地址合规校验（`google_redirect_uri_eligible`）、全响应/422 错误体/日志脱敏、Google 与飞书真实客户端凭据探测（飞书成功即丢弃 `tenant_access_token` 并细分 `10003` / `10014`）；
  4. 完成工作区沙箱三层隔离与存量沙箱一次性在线清理：在 `src/dalton/settings.py` 与 `src/ptc_agent/core/sandbox/ptc_sandbox.py` 按目标键名与 `${VAR}` 源变量名双检黑名单 `SERVER_ONLY_CREDENTIAL_ENV_NAMES`（含飞书事件验签双键）并接入高熵值擦除；在 `src/server/services/computer_manager/_mcp.py`（`_vault_snapshot`、`_settle_vault`、`push_user_vault`）与 `src/ptc_agent/core/sandbox/assets.py`（`_vault_is_behind`、`_publish_changed_vault`）前置剔除 `SANDBOX_EXCLUDED_FEISHU_VAULT_KEYS`；在 `src/server/app/setup.py` 启动 `SandboxFeishuVaultScrubber` 并在 `computer_manager/_lifecycle.py` 沙箱就绪点接入未清理核验，上线后自动从已运行和下次启动沙箱的已落盘 `_internal/.vault_secrets.json` 中删除专用飞书凭据，失败按 30 秒周期自动重试并在 `dalton_sandbox_feishu_vault_scrub` 记录完成状态（后端与网关受控读取保持原状）；
  5. 对外唯一导出 `get_credential_group()`、`resolve_credential_group()`（含 `resolve_feishu_app_credentials()`、`get_feishu_event_credentials()`、`google_oauth_ready()`、`feishu_app_ready()`）供个人连接模块（`docs/dalton/features/google-workspace-official.md`）、内部兼容端点与渠道网关统一调用，使全部消费者通过同一契约读取凭据；内部兼容端点 `POST /api/v1/dalton/channels/internal/data-task-notifications/feishu-credentials` 调用 `resolve_credential_group("feishu_app")`——当环境与数据库均无飞书应用凭据时**每次请求实时读取主管理员 Vault 并更新本进程槽位**，原样保持 `200 + {credentials: {DALTON_FEISHU_APP_ID, DALTON_FEISHU_APP_SECRET}}` 包络、`require_channel_service_token`、`CHANNEL_GATEWAY` / `CHANNEL_FEISHU` 依赖与既有错误码（网关零改动，满足现网「Vault 换钥后立即重启网关」实时生效）；
  6. 前端 `web/src/hooks/useCapabilities.ts`（开启 `refetchOnWindowFocus: true` 与 60 秒 `staleTime`）、`web/src/pages/Settings/{sections.ts,Settings.tsx,components/SettingsRail.tsx}`（多用户模式对 `deploymentCredentials` 执行 `minTier: 'admin'` 门禁，`DALTON_AUTH_MODE=oss` 免密模式在侧栏与 `?tab=deploymentCredentials` 放行渲染纯静态「请先启用管理员登录模式」提示页）及懒加载管理面板 `DaltonDeploymentCredentialsPanel.tsx`（动态展示基于个人连接设计路由常量生成的回调地址、Google 回调条件横幅、飞书五态徽标与事件验签双键输入框、三态布尔开关）；同步交付 `init.sh` 引导提示、`STANDALONE-DEPLOY.md` 与 `/help` 指南 `admin-integrations.mdx`。
- **第 1 批必过测试与验收落点**：
  - `tests/unit/server/services/setup_settings/test_setup_settings.py`：
    - 验证 Dalton 下 `/api/v1/setup/*` 保持关闭、`autodetect=False` 保持不变、首次 `take_snapshot()` 前完成 `KeySpec` 去重合并且零 `lru_cache`（最近最少使用缓存）重入；
    - **核心空库（无管理员、无 Vault）保存凭据立即生效与严格 Vault 异常归类（Codex A + Codex B1 + Grok B2）**：验证核心空库无主管理员（`owner_unconfigured`）及有管理员但 Vault 无成对飞书应用凭据（`vault_credentials_missing`）时收成 `feishu_vault_pair=None, feishu_vault_error=False`（`source="unset"`），管理员保存 Google OAuth、飞书凭据与开关后 `load_at_boot()` / `refresh()` 正常完成并**立即生效**；验证本地认证模式下主管理员角色表数据库查询异常直接归为 `vault_unavailable`（`feishu_vault_error=True, source="vault_error"`）并保持飞书应用双键写保护，其他凭据与飞书事件验签双键照常生效；
    - **启用 `loads_saved_settings()` 存量数据核验（Grok B）**：上线前只读核查生产库 `deployment_settings` 历史残留行情况，单测覆盖空表、合法存量行导出及未注册残留键隔离；
    - **凭据组唯一来源与同修订号一致性（Grok A + Codex A）**：验证 `get_credential_group()` 在 `.env` 配妥整对时取 `_at_start` 就绪、仅配单边键时锁定 `env` 返回 `None`；`feishu_app` 遵循 `env > saved > vault_readonly` 唯一来源，数据库仅存单边键且 Vault 存有整对时锁定 `saved` 返回 `None`；双工作进程并发轮换下 `REPEATABLE READ` 快照始终按同一 `revision` 返回，坏密文经 `SAVEPOINT` 隔离且残缺组整体剔除；
    - **提交后本地刷新异常容错与通知必达（Codex B）**：验证数据库事务提交后若本工作进程 `refresh()` 回调抛错，`_unapplied` 保留变更键、`publish_changed()` 照常发送 Redis 通知，且 `PUT` 接口返回 `200 OK`、已提交 `revision` 与 `pending_apply=True`；
  - `tests/unit/dalton/test_deployment_credentials_api.py`（新增）：
    - 验证 `local` / `supabase` 会话管理员放行与普通成员 `403`、`X-Service-Token` 返回 `403`、`DALTON_AUTH_MODE=oss` 免密身份及工作区沙箱网络直连调用一律返回 `403 login_mode_required`；
    - 验证当时第 1 批的 6 项凭据白名单（含 `DALTON_FEISHU_ENCRYPT_KEY` 与 `DALTON_FEISHU_VERIFICATION_TOKEN`）写入与读取、成组半套返回 `422`、布尔三态（开启 `"true"` / 关闭 `"false"` / 恢复默认 `DELETE` 删行）、过期或缺失 `expected_revision` 返回 `409`、`.env` 锁定时返回 `409 env_locked`；
    - **第 1 批 Vault 只读、`vault_error` 分离与事件验签双键独立可写核验（Codex A1 + Grok B2）**：验证对 `user_vault_secrets` 零写入；主管理员 Vault 存在飞书应用凭据时 `GET` 对应用双键返回 `vault_readonly` 并回显 `App ID`、Vault 查询异常时返回独立 `vault_error`（隐藏空 `App ID`），两种状态下修改应用双键均返回 `409 feishu_bot_readonly_in_batch1`，而修改 `DALTON_FEISHU_ENCRYPT_KEY / VERIFICATION_TOKEN` 正常保存生效；验证 `GET` 返回的标准回调地址与个人连接设计导出的路由常量拼接结果完全一致；
    - **审计表同角色防清空触发器核验（Grok B + Codex B）**：验证同事务追加 `d0XX` 审计记录，且在同一数据库所有者账号下执行 `UPDATE`、`DELETE` 与 `TRUNCATE dalton_deployment_settings_audit` 均被语句级触发器拦截抛出异常；
    - **Google 回调地址前置条件与真实令牌端点契约核验（Codex A + Grok B）**：验证裸内网 IP、私有后缀或非回环 `http://` 返回 `google_redirect_uri_eligible=False` 及原因码，公网后缀 `https://` 与回环地址返回 `True`；核对并固化 Google 官方 `https://oauth2.googleapis.com/token`（`invalid_grant` 判有效、`invalid_client` / `unauthorized_client` 判无效）与飞书官方 `tenant_access_token/internal`（`code == 0` 立即丢弃真实 `tenant_access_token`，细分 `10003` / `10014` 与密钥错误）响应夹具；覆盖全响应/422 错误体/日志零密钥回显；
  - `tests/unit/dalton/test_sandbox_feishu_vault_isolation.py`（新增，**Codex A5 + r6 高-2 专项验收**）：
    - 验证环境变量构造（`ptc_sandbox.py:_deployment_env_vars`、`sanitize_sandbox_env_vars`）按目标键名与 `${VAR}` 源变量名双检剔除 `SERVER_ONLY_CREDENTIAL_ENV_NAMES`（含飞书应用密钥与事件验签双键）；
    - 验证沙箱 Vault 文件同步（`computer_manager/_mcp.py` 的 `_vault_snapshot` / `_settle_vault` / `push_user_vault` 与 `sandbox/assets.py` 的 `_vault_is_behind` / `_publish_changed_vault`）在首次创建、资产重同步与网页更新 Vault 推送场景下剔除专用飞书凭据并保留普通用户密钥；
    - **存量沙箱已落盘旧飞书密钥一次性在线清理与重试验收（Codex r6 高-2）**：以 **「已运行沙箱与已停止沙箱的磁盘 `_internal/.vault_secrets.json` 均已落盘旧飞书密钥（覆盖混存普通用户密钥与仅存飞书密钥两种文件形态），且 `mcp_config_version` 保持原值、管理员零 Vault 改动、用户零新对话发起」** 为初始状态启动后端，验证 `SandboxFeishuVaultScrubber` 自动在线删除已运行沙箱磁盘文件中的专用飞书凭据并写入 `dalton_sandbox_feishu_vault_scrub(status='cleaned')`；注入运行时瞬时失败后验证记录 `status='failed'` 与 `attempt_count` 递增，并在下一轮巡检自动重试完成清理；随后启动原先处于 `stopped` 的沙箱（`mcp_changed=False, skills_changed=False`），验证启动就绪阶段自动清理旧飞书密钥并记录 `status='cleaned'`；同时验证研报投递 `report_delivery.py`、网关兼容端点与脱敏器按部署凭据读取；
  - `tests/unit/dalton/test_core_capabilities_gate.py`、`tests/unit/dalton/test_data_task_notifications.py` 与 `integrations/dalton-channel-gateway/test/data-task-notifications.test.ts`：
    - 验证 `get_credential_group("google_oauth" | "feishu_app" | "feishu_event")`、`resolve_credential_group()`、`google_oauth_ready()`、`feishu_app_ready()` 返回结构与唯一来源优先级、Google 回调地址未满足条件时 `google_oauth_ready()` 返回 `False`、三态布尔显式 `"false"` 优先关闭默认开启项及兼容推导项；
    - **网关兼容端点包络验收**：验证 `POST /api/v1/dalton/channels/internal/data-task-notifications/feishu-credentials` 按「环境变量 > 网页保存值」返回飞书应用凭据，管理员在部署设置页换钥并重启渠道网关后，新网关进程凭新密钥通过飞书鉴权并正常投递；`200` 包络、服务令牌鉴权、`CHANNEL_FEISHU` 依赖与既有错误码原样保持；
  - `tests/unit/dalton/test_b3_part2_content_coverage_share_docs.py` 与**全仓环境变量清单静态对账测试（Grok B + Codex B）**：
    - 验证 `admin-integrations.mdx` 包含飞书事件验签双键说明、Google 回调域名条件与 Everflow 第 1 批只读说明，核心版其余文档零违禁词、Everflow SHA-256 快照一致；
    - 静态扫描 `.env.core.example`、`.env.example`、`web/.env.dalton`、`scripts/standalone/*.sh`、`scripts/dalton/ops/**/*.sh` 与源码读取项，断言全部配置键归入 §1 四类表、§1.6 内部运行期豁免集或 §7 待复核变量族；
  - `web/src/hooks/__tests__/useCapabilities.test.tsx`、`web/src/pages/Settings/__tests__/sections.capabilities.test.ts`、`web/src/pages/Settings/__tests__/Settings.test.tsx`、`web/src/pages/Settings/panels/dalton/__tests__/DaltonDeploymentCredentialsPanel.test.tsx`：
    - 验证 `DALTON_AUTH_MODE=oss` 下侧栏与 `?tab=deploymentCredentials` 直接渲染静态提示页（零凭据接口请求），`local` / `supabase` 模式下非管理员隐藏侧栏且直达访问跳回 `?tab=account`；
    - 验证 `google_redirect_uri_eligible === false` 横幅与开关置灰、飞书 `vault_readonly` 与 `vault_error` 徽标区分及事件验签双键独立编辑、60 秒 `staleTime` 窗口聚焦重取、核心默认搜索索引零专有词泄漏；
  - **独立核心版空库与个人连接跨模块联调验收（含三类来源契约核验，Codex r6 高-1）**：在 `DALTON_AUTH_MODE=local` 合规 HTTPS 域名下运行 `init.sh` 拉起双工作进程服务栈（验证沙箱直连凭据接口返回 `403`）→ `/setup/admin` → `/setup/model` → 「集成凭据」复制由路由常量生成的实际回调地址、保存 B1 凭据并打开个人连接器开关 → 与 `docs/dalton/features/google-workspace-official.md` 共用 `get_credential_group()` / `resolve_credential_group()` 联调走通成员授权闭环，同时覆盖生产 Google 环境锁定（`source="env"`）、Everflow 飞书主管理员 Vault 只读回退（`source="vault_readonly"`）及核心版网页保存飞书应用与 `"feishu_event"` 验签双键（`source="saved"`）三种来源场景（成员 OAuth 回调、`state` 核销、会话校验、回调日志脱敏与个人令牌刷新专项测试见个人连接设计）。

### 第 2 批（最终定稿 · r12）：公开金融与 SEC、网页搜索抓取动态密钥池、云沙箱全量提供商密钥保护与通用部署项（B2 + B3 + B4 共 49 项：开放 26 项、合并 2 项、剔除 21 项）

#### 5.2.1 第 2 批 49 项字段逐项定稿总表（B2 6 项 + B3 8 项 + B4 35 项）

`EDGAR_SANDBOX_IDENTITY` 为 sync16 基线盘点新增，不属于第 2 批原批次。部署形态分流唯一调用 `src.dalton.profile.resolve_profile()`（区分 `DeploymentProfile.EVERFLOW` 与 `DeploymentProfile.CORE`），可选能力联动唯一调用 `src.dalton.capabilities.has_capability()`（`CapabilityId`）。表中 **49 项**逐一写明字段分组、机密属性、双形态默认值、双形态展示规则、环境变量锁定（`source="env"`）时的界面展示、保存后生效时机（统一归入 **立即［含跨进程通知收敛］ / 下一轮对话 / 新建或重新创建电脑 / 需重建镜像** 四档并附组件级说明）以及连通性探测规则（10 类探测写明请求端点与成功判定，其余项写明本地校验或无远程探测）：

| 子表 | 变量名 | 字段分组（`credential_group`） | 是否机密 | 默认值（Everflow / 核心安装） | Everflow 是否展示 | 核心安装是否展示 | 环境变量锁定（`source="env"`）时的显示 | 保存后生效时机 | 连通性探测（探测端点与成功判定） |
|---|---|---|---|---|---|---|---|---|---|
| **B2** | `SEC_USER_AGENT` | `sec_identity` | 否 | `DaltonResearch sec-contact@example.com`（代码默认占位符，未显式配置时显示 `source="unset"`） | 展示（`{EVERFLOW, CORE}`） | 展示（`{EVERFLOW, CORE}`） | 蓝色只读徽标「由服务器环境变量提供（只读）」，回显统一解析后的生效 `User-Agent` 文本；若锁定源自兼容别名则标明实际变量名，并提示移除 `.env` 对应行重建容器后可改为网页维护 | **立即 / 新建或重新创建电脑**（后端在展开 MCP 配置前同步派生值并立即生效、其余进程经 Redis 通知/60s 轮询收敛；新建或通过「更改规格」重新创建的工作区电脑［及下次重连的本机与受信任 SSH 电脑］使用新值，页面附「管理计算机」入口） | 本地格式校验（须含机构标识与合法联系邮箱，无远程探测） |
| **B2** | `EDGAR_IDENTITY` | 合并至 `sec_identity`（兼容别名，共享单一输入框） | 否 | 由 `resolve_sec_user_agent()` 统一派生同值 | 合并至 `SEC_USER_AGENT` 卡片 | 合并至 `SEC_USER_AGENT` 卡片 | `.env` 显式赋值时锁定主字段 `SEC_USER_AGENT` 只读（同时设置 `SEC_USER_AGENT` 时按 `SEC_USER_AGENT > EDGAR_IDENTITY` 取唯一生效值并覆盖后端、数据任务与沙箱） | **立即 / 新建或重新创建电脑**（在重建 MCP 配置前同步派生，并由 `plugins/dalton_sec/mcp.json` 一并传给新建、重建或重连的工作区电脑） | 随主字段执行本地格式校验 |
| **B2** | `DALTON_SEC_USER_AGENT` | 合并至 `sec_identity`（历史兼容别名，连同 `DALTON_DATA_TASK_SEC_USER_AGENT` 纳入锁定检测与数据任务同源转发） | 否 | 空（缺省 `SEC_USER_AGENT` 与 `EDGAR_IDENTITY` 时兼容回退本项） | 合并至 `SEC_USER_AGENT` 卡片 | 合并至 `SEC_USER_AGENT` 卡片 | `.env` 显式赋值时锁定主字段 `SEC_USER_AGENT` 只读并标明来源变量名 | **立即 / 新建或重新创建电脑**（保留 `.env` 兼容回退，`task_config.py` 转发统一写入 `resolve_sec_user_agent()` 结果） | 随主字段执行本地格式校验 |
| **B2** | `FMP_API_KEY` | `fmp` | 是 | 空（缺省时具备替代源的股票/财报工具回退免密钥 `yfinance`，FMP 专属宏观/大宗/外汇工具返回 `client_unavailable`） | 展示（`{EVERFLOW, CORE}`） | 展示（`{EVERFLOW, CORE}`） | 蓝色只读徽标，密码框显示固定掩码 `••••••••` 并置灰输入与清除按钮，保留「测试连通性」按钮 | **立即 / 新建或重新创建电脑**（后端 `replace_fmp_client()` + `reset_data_providers()` 立即生效，客户端缓存、行情路由 `quota_marker_reset()` 与 `429` 配额标记按密钥指纹隔离；保持在脱敏集合之外，沙箱可见性与按值过滤同 `.env` 一致，新建或重新创建的工作区电脑使用新密钥，页面附「管理计算机」入口） | 复用 `key_test.py` 端点并在 `probes.py` 核验响应体：`GET https://financialmodelingprep.com/stable/profile?symbol=AAPL`（请求头 `apikey: <key>`）；HTTP `200` 且 JSON 为非空列表（无 `"Limit Reach"`）判 `valid` |
| **B2** | `ALPHA_VANTAGE_API_KEY` | —（剔除网页编辑，留归 `.env`） | 是 | 空 | 隐藏（剔除网页项，见 §5.2.2） | 隐藏（剔除网页项，见 §5.2.2） | 网页隐藏此字段 | —（自定义插件密钥在「插件 → 密钥」维护） | 无远程探测 |
| **B2** | `X_BEARER_TOKEN` | —（剔除网页编辑，归口个人密钥库） | 是 | 空 | 隐藏（归口个人密钥库，见 §5.2.2） | 隐藏（归口个人密钥库，见 §5.2.2） | 网页隐藏此字段 | —（成员在「插件 → 密钥」保存后同步沙箱；内置服务保留宿主机 `.env` 回退兼容） | 无远程探测 |
| **B3** | `TAVILY_API_KEY` | `tavily` | 是 | 空 | 展示（`{EVERFLOW, CORE}`，标明部署默认 `serper`、本项供成员个人选用） | 展示（`{EVERFLOW, CORE}`，标明核心安装默认主搜索服务商） | 蓝色只读徽标，固定掩码 `••••••••`，置灰输入与清除，保留探测按钮 | **下一轮对话**（每轮对话启动组装 `WebSearch`；分别展示「密钥已配置」与「当前路由在用 / 成员可选」状态） | 复用 `key_test.py`：`POST https://api.tavily.com/search`（`Authorization: Bearer <key>`，`{"query":"market news","max_results":1}`）；HTTP `<300` 判成功 |
| **B3** | `SERPER_API_KEY` | `serper` | 是 | 空 | 展示（`{EVERFLOW, CORE}`，标明部署默认主搜索服务商） | 展示（`{EVERFLOW, CORE}`，成员可选或无 Tavily 时自动启用） | 蓝色只读徽标，固定掩码 `••••••••`，置灰输入与清除，保留探测按钮 | **下一轮对话** | 复用 `key_test.py`：`POST https://google.serper.dev/search`（`X-API-KEY: <key>`，`{"q":"market news","num":1}`）；HTTP `<300` 判成功 |
| **B3** | `EXA_API_KEY` | `exa` | 是 | 空 | 展示（`{EVERFLOW, CORE}`，成员可选） | 展示（`{EVERFLOW, CORE}`，成员可选） | 蓝色只读徽标，固定掩码 `••••••••`，置灰输入与清除，保留探测按钮 | **下一轮对话** | 复用 `key_test.py`：`POST https://api.exa.ai/search`（`x-api-key: <key>`，`{"query":"market news","numResults":1}`）；HTTP `<300` 判成功 |
| **B3** | `BOCHA_API_KEY` | `bocha` | 是 | 空 | 展示（`{EVERFLOW, CORE}`，成员可选） | 展示（`{EVERFLOW, CORE}`，成员可选） | 蓝色只读徽标，固定掩码 `••••••••`，置灰输入与清除，保留探测按钮 | **下一轮对话** | 复用 `key_test.py` 端点并在 `probes.py` 解析响应体：`POST https://api.bochaai.com/v1/web-search`（`Authorization: Bearer <key>`，`{"query":"market news","count":1}`）；HTTP `<300` 且 JSON `code == 200` 判成功 |
| **B3** | `FIRECRAWL_API_KEY`（含动态池 `FIRECRAWL_API_KEY_2…N`） | `firecrawl_keys`（`secret_list` 可增删列表，`key_pools` 独占网页写入，上限 16 槽） | 是 | 空列表（双形态 `fetch_chain` 均优先走内置免密钥 `inhouse`，配置后作为第 2 顺位回退） | 展示（`{EVERFLOW, CORE}`） | 展示（`{EVERFLOW, CORE}`，`agent_config.core.yaml` 对齐 `["inhouse","firecrawl"]`） | 启动环境存在任一去空白后非空池键时整池单一环境来源锁定（空占位值视同未设置；锁定后忽略库内旧池行），完整运行并只读展示全部连续非空槽位（含旧环境 `> 16` 槽）且支持逐槽探测；仅设非空 `_k` 缺主键时展示待启用诊断横幅 | **立即**（当前进程立即更新、其余进程经 Redis 通知收敛；运行期 `firecrawl.py`、页面与探测共用 `resolve_firecrawl_key_pool()` 快照） | 逐槽请求 `POST <_firecrawl_base()>/v2/map`（探测已存 `saved` 槽位时核验 `expected_revision` 防并发重排错位；`Authorization: Bearer <slot_key>`）；HTTP `<300` 判成功 |
| **B3** | `FIRECRAWL_BASE_URL` | —（剔除网页编辑，留归 `.env`） | 否 | `https://api.firecrawl.dev` | 隐藏（外部数据与密钥去向边界，见 §5.2.2） | 隐藏（外部数据与密钥去向边界，见 §5.2.2） | 网页隐藏此字段 | —（自建实例在 `.env` 配置后重建 `backend` 容器） | 无远程探测 |
| **B3** | `PARALLEL_API_KEY` | `parallel` | 是 | 空 | 展示（`{EVERFLOW, CORE}`，成员可选） | 展示（`{EVERFLOW, CORE}`，成员可选） | 蓝色只读徽标，固定掩码 `••••••••`，置灰输入与清除，保留探测按钮 | **下一轮对话** | 复用 `key_test.py`：`POST https://api.parallel.ai/v1/search`（`x-api-key: <key>`，`{"search_queries":["market news"],"advanced_settings":{"max_results":1}}`）；HTTP `<300` 判成功 |
| **B3** | `SEARCH_PROVIDER_MIN_TIER` | —（剔除网页编辑，留归 `.env`） | 否 | 空（`HOST_MODE=oss` 免套餐档位限制） | 隐藏（上游云平台专属，见 §5.2.2） | 隐藏（上游云平台专属，见 §5.2.2） | 网页隐藏此字段 | — | 无远程探测 |
| **B4** | `BRAND_NAME` | `None` | 否 | Everflow：`Everflow`；核心安装：`Dalton`（由 `resolve_profile()` 决定） | 展示（`{EVERFLOW, CORE}`） | 展示（`{EVERFLOW, CORE}`，新装免写锁定，升级仅自动释放带安装器标记项） | 蓝色只读徽标，回显当前品牌名称文本并附 `.env` 解锁说明 | **需重建镜像**（后端 `capabilities.brandName` 与分享载荷立即生效；前端 SPA 主界面标题/字标/i18n `{brand}` 与 `/help` 站点的运行期动态切换归入第 4 批 `public-config`，第 4 批前静态构建可通过 `--build-arg VITE_BRAND_NAME=<品牌>` 重新构建 `edge` 镜像生效） | 本地非空与长度校验（无远程探测） |
| **B4** | `DALTON_TIMEZONE` | `None` | 否 | Everflow：`Asia/Shanghai`；核心安装：`UTC` | 展示（`{EVERFLOW, CORE}`） | 展示（`{EVERFLOW, CORE}`，升级仅自动释放带安装器标记项或由 `--unlock-web-settings` 解锁） | 蓝色只读徽标，回显当前 IANA 时区名 | **下一轮对话**（`get_dalton_config.cache_clear()` 刷新后，新轮次提示词采用新时区；自治巡检及采用部署默认时区的预算日切立即按新时区计算，已单独保存预算配置时区的账户优先沿用已存时区） | 本地 `zoneinfo.ZoneInfo` 合法时区名校验（无远程探测） |
| **B4** | `DALTON_INVITE_EMAIL_DOMAIN` | `None` | 否 | `team.dalton.local` | 隐藏（`profiles={CORE}`，Everflow 使用企业邮箱登录） | 展示（`profiles={CORE}`，`upgrade.sh` 原样保留存量已有邀请域名） | 蓝色只读徽标，回显当前默认邮箱域名后缀 | **立即**（当前进程立即更新、其余进程经 Redis 通知收敛，后续新建本地账号与邀请链接即采用新后缀） | 本地合法域名语法校验（无远程探测） |
| **B4** | `DALTON_OPERATOR_LLM_ENDPOINTS` | —（剔除网页编辑，留归 `.env`） | 否 | 空 | 隐藏（宿主机私网豁免边界，见 §5.2.2） | 隐藏（宿主机私网豁免边界，见 §5.2.2） | 网页隐藏此字段 | —（修改 `.env` 后重建 `backend` 容器） | 无远程探测 |
| **B4** | `DALTON_DISABLED_PROVIDERS` | `None` | 否 | 空（全部已配置供应商可用） | 展示（`{EVERFLOW, CORE}`） | 展示（`{EVERFLOW, CORE}`） | 蓝色只读徽标，回显逗号分隔禁用供应商列表 | **立即**（当前进程立即更新、其余进程经 Redis 通知收敛） | 本地供应商标识校验（无远程探测） |
| **B4** | `DALTON_ASSIST_FALLBACK_MODEL` | `None` | 否 | 空（按内置辅助模型链自动选择） | 展示（`{EVERFLOW, CORE}`） | 展示（`{EVERFLOW, CORE}`） | 蓝色只读徽标，回显兜底模型标识列表 | **立即**（当前进程立即更新、其余进程经 Redis 通知收敛） | 本地校验系统目录非 `contributor` 模型变体（无远程探测） |
| **B4** | `DALTON_BUDGET_GATE` | `None`（`boolean_one` 开关） | 否 | 关闭（未设置；开启写入 `"1"`，关闭删行） | 展示（`{EVERFLOW, CORE}`） | 展示（`{EVERFLOW, CORE}`） | 蓝色只读徽标，按启动环境值只读展示开/关状态 | **立即**（当前进程立即更新、其余进程经 Redis 通知收敛，下一次对话回合准入即按新状态检查） | 无远程探测 |
| **B4** | `DALTON_COMPUTER_CLI_TOKENS_ENABLED` | —（剔除网页编辑，留归 `.env`） | 否 | `false` | 隐藏（多用户同机身份隔离边界，见 §5.2.2） | 隐藏（多用户同机身份隔离边界，见 §5.2.2） | 网页隐藏此字段 | — | 无远程探测 |
| **B4** | `DALTON_ARTIFACT_PUBLISHING_ENABLED` | `None`（三态 `boolean`） | 否 | Everflow：`false`（生产 `.env` 常开 `true`）；核心安装：`true` | 展示（`{EVERFLOW, CORE}`） | 展示（`{EVERFLOW, CORE}`） | 蓝色只读徽标，三态开关锁定展示环境生效态 | **下一轮对话**（接口与 `capabilities` 经 Redis 通知收敛，主智能体 `reply_to_comment` 工具在下一轮对话更新挂载） | 无远程探测 |
| **B4** | `DALTON_CAP_COLLEAGUE_SHARING` | `None`（三态 `boolean`） | 否 | Everflow：`true`；核心安装：`false`（由 `CapabilityId.COLLEAGUE_SHARING` 定义） | 展示（`{EVERFLOW, CORE}`） | 展示（`{EVERFLOW, CORE}`） | 蓝色只读徽标，三态开关锁定展示环境生效态 | **下一轮对话**（共享接口与 `capabilities` 经 Redis 通知收敛，跨区工具与 `<activity>` 在下一轮对话更新） | 无远程探测 |
| **B4** | `DALTON_COLLEAGUE_DISPATCH_ENABLED` | `None`（三态 `boolean`） | 否 | Everflow：`false`；核心安装：`false`（写入与运行期执行双端均要求 `has_capability(CapabilityId.COLLEAGUE_SHARING)` 为真） | 展示（`{EVERFLOW, CORE}`） | 展示（`{EVERFLOW, CORE}`，未开启同事工作区共享时界面置灰且后端拒绝开启写入） | 蓝色只读徽标，三态开关锁定展示环境生效态 | **下一轮对话**（后端 `is_colleague_dispatch_enabled()` 鉴权经 Redis 通知收敛，研究总监 `<role>` 提示词在下一轮对话更新） | 无远程探测 |
| **B4** | `SANDBOX_PROVIDER` | `None`（`select`：`docker` / `daytona` / `e2b`） | 否 | Everflow：`docker`；核心安装：`docker` | 展示（`{EVERFLOW, CORE}`） | 展示（`{EVERFLOW, CORE}`，升级仅自动释放带安装器标记项或由 `--unlock-web-settings` 解锁） | 蓝色只读徽标，下拉框只读展示启动环境锁定的提供商名称 | **新建或重新创建电脑**（切换会改变后续新建工作区计算机的运行位置与文件驻留平台；已创建存量电脑保持原提供商底座，页面常驻说明条） | 无远程探测 |
| **B4** | `DAYTONA_API_KEY` | `daytona` | 是 | 空 | 展示（`{EVERFLOW, CORE}`，`daytona` 为默认提供商或位于 YAML `offered_providers` 时［零实例同样适用］置灰清除并说明；存在存量实例时换钥弹出重连确认） | 展示（`{EVERFLOW, CORE}`，`daytona` 为默认提供商或位于 YAML `offered_providers` 时［零实例同样适用］置灰清除并说明；存在存量实例时换钥弹出重连确认） | 蓝色只读徽标，固定掩码 `••••••••`，置灰输入与清除，保留探测按钮 | **新建或重新创建电脑**（提供商缓存经 Redis 通知重建，对新建及同一云账号下后续唤醒重连的 Daytona 沙箱生效；存在存量实例时换钥需确认账号一致性） | 复用 `key_test.py`：`GET https://app.daytona.io/api/sandbox?limit=1`（或 `daytona.base_url`，`Authorization: Bearer <key>`）；HTTP `<300` 判成功 |
| **B4** | `DAYTONA_SECRET_NAMESPACE` | —（剔除网页编辑，留归 `.env`） | 否 | 空 | 隐藏（由部署运维管理，见 §5.2.2） | 隐藏（由部署运维管理，见 §5.2.2） | 网页隐藏此字段 | — | 无远程探测 |
| **B4** | `E2B_API_KEY` | `e2b` | 是 | 空 | 展示（`{EVERFLOW, CORE}`，`e2b` 为默认提供商或位于 YAML `offered_providers` 时［零实例同样适用］置灰清除并说明；存在存量实例时换钥弹出重连确认） | 展示（`{EVERFLOW, CORE}`，`e2b` 为默认提供商或位于 YAML `offered_providers` 时［零实例同样适用］置灰清除并说明；存在存量实例时换钥弹出重连确认） | 蓝色只读徽标，固定掩码 `••••••••`，置灰输入与清除，保留探测按钮 | **新建或重新创建电脑**（提供商缓存经 Redis 通知重建，对新建及同一云账号下后续唤醒重连的 E2B 沙箱生效；存在存量实例时换钥需确认账号一致性） | 复用 `key_test.py`：`GET https://api.e2b.app/sandboxes?limit=1`（或 `.env` 固定的 `e2b.api_url` / `e2b.domain`，`X-API-Key: <key>`）；HTTP `<300` 判成功 |
| **B4** | `E2B_SECRET_NAMESPACE` | —（剔除网页编辑，留归 `.env`） | 否 | 空 | 隐藏（由部署运维管理，见 §5.2.2） | 隐藏（由部署运维管理，见 §5.2.2） | 网页隐藏此字段 | — | 无远程探测 |
| **B4** | `E2B_DOMAIN` | —（剔除网页编辑，留归 `.env`） | 否 | 空（官方云默认 `e2b.app`） | 隐藏（私有集群网络拓扑边界，见 §5.2.2） | 隐藏（私有集群网络拓扑边界，见 §5.2.2） | 网页隐藏此字段 | — | 无远程探测 |
| **B4** | `E2B_API_URL` | —（剔除网页编辑，留归 `.env`） | 否 | 空（官方云默认 `https://api.e2b.app`） | 隐藏（私有集群网络拓扑边界，见 §5.2.2） | 隐藏（私有集群网络拓扑边界，见 §5.2.2） | 网页隐藏此字段 | — | 无远程探测 |
| **B4** | `E2B_SANDBOX_URL` | —（剔除网页编辑，留归 `.env`） | 否 | 空 | 隐藏（私有集群网络拓扑边界，见 §5.2.2） | 隐藏（私有集群网络拓扑边界，见 §5.2.2） | 网页隐藏此字段 | — | 无远程探测 |
| **B4** | `PLUGIN_MARKETPLACE_URL` | `plugin_marketplace`（成组绑定；已存令牌时改地址须重填令牌并二次确认） | 否 | 空（缺省时收起插件市场 Discover 目录） | 展示（`{EVERFLOW, CORE}`） | 展示（`{EVERFLOW, CORE}`） | 同组任一键在 `.env` 非空时整组蓝色只读锁定，回显仓库 URL | **立即**（当前进程立即生效、其余进程经 Redis 通知收敛；探测、目录校验与实际下载全程传递同一 `revision` 快照，缓存按 `r{revision}:{url}` 隔离，日志仅记录主机名） | 单次绑定 `(revision, url, token)` 探测（已存项核验 `expected_revision`，仅接受纯净 `https://` 且无 `userinfo`、无查询参数、无片段的地址）：公开仓库或归档经 `pin_public_url` 校验首跳可达；私有 GitHub 仓库请求 `GET https://api.github.com/repos/<owner>/<repo>/commits/<ref>?per_page=1`（仅首跳带令牌），HTTP `200/302` 判成功 |
| **B4** | `PLUGIN_MARKETPLACE_TOKEN` | `plugin_marketplace`（选填组合，填本项须同填 URL） | 是 | 空 | 展示（`{EVERFLOW, CORE}`） | 展示（`{EVERFLOW, CORE}`） | 同组任一键在 `.env` 非空时整组蓝色只读锁定，密码框显示固定掩码 `••••••••` | **立即** | 同上（探测、`lists_source` 与下载压缩包统一消费同一 `MarketplaceCredentialSnapshot` 快照，仅首跳向该仓库的 `https://api.github.com` 路径发送令牌，HTTP `200` 判成功） |
| **B4** | `AUTOMATION_WEBHOOK_URL` | —（剔除网页编辑，留归 `.env`） | 是（常含内嵌令牌） | 空 | 隐藏（全实例自动化结果外发去向边界，见 §5.2.2） | 隐藏（全实例自动化结果外发去向边界，见 §5.2.2） | 网页隐藏此字段 | —（修改 `.env` 后重建 `backend` 容器） | 无远程探测 |
| **B4** | `AUTOMATION_WEBHOOK_SECRET` | —（剔除网页编辑，留归 `.env`） | 是 | 空 | 隐藏（与 `AUTOMATION_WEBHOOK_URL` 成对留归 `.env`，见 §5.2.2） | 隐藏（与 `AUTOMATION_WEBHOOK_URL` 成对留归 `.env`，见 §5.2.2） | 网页隐藏此字段 | —（修改 `.env` 后重建 `backend` 容器） | 无远程探测 |
| **B4** | `APNS_KEY_ID` | `apns`（四键必填组） | 否 | 空 | 展示（`{EVERFLOW, CORE}`，默认折叠） | 展示（`{EVERFLOW, CORE}`，默认折叠） | 四键或服务器路径键 `APNS_PRIVATE_KEY_PATH` 任一在 `.env` 非空时整组蓝色只读锁定，回显 10 位 Key ID | **立即**（当前进程重算 `APNS_ENABLED` 并调用 `replace_apns_client()` 退役旧实例：在途单次发送跑完即 `aclose()`，已取旧实例及排队等待调用转交新客户端或按清钥终止） | 本地校验 10 位字母数字格式及同组 `.p8` 私钥 ECDSA P-256 PEM 解析有效（无远程探测） |
| **B4** | `APNS_TEAM_ID` | `apns`（四键必填组） | 否 | 空 | 展示（`{EVERFLOW, CORE}`，默认折叠） | 展示（`{EVERFLOW, CORE}`，默认折叠） | 同上整组蓝色只读锁定，回显 10 位 Team ID | **立即** | 本地校验 10 位字母数字格式（无远程探测） |
| **B4** | `APNS_PRIVATE_KEY` | `apns`（四键必填组，多行密文框） | 是 | 空 | 展示（`{EVERFLOW, CORE}`，默认折叠） | 展示（`{EVERFLOW, CORE}`，默认折叠） | 同上整组蓝色只读锁定，显示固定掩码 `••••••••`（若由 `APNS_PRIVATE_KEY_PATH` 锁定则徽标注明本地密钥文件提供并保持原有按需读文件行为） | **立即** | 本地内存校验 PEM 私钥结构与 ECDSA P-256 曲线有效（零日志回显，无远程探测） |
| **B4** | `APNS_PRIVATE_KEY_PATH` | —（剔除网页编辑，留归 `.env`，参与 `apns` 环境锁定检测） | 否 | 空 | 隐藏（宿主机本地文件路径隔离，见 §5.2.2） | 隐藏（宿主机本地文件路径隔离，见 §5.2.2） | `.env` 设置本项时将网页 `apns` 四键整组标为蓝色只读锁定 | —（修改 `.env` 后重建 `backend` 容器） | 无远程探测 |
| **B4** | `APNS_BUNDLE_IDS` | `apns`（四键必填组） | 否 | 空 | 展示（`{EVERFLOW, CORE}`，默认折叠） | 展示（`{EVERFLOW, CORE}`，默认折叠） | 同上整组蓝色只读锁定，回显逗号分隔 Bundle ID 列表 | **立即** | 本地校验至少含 1 个合法反向域名格式 Bundle ID（无远程探测） |
| **B4** | `SENTRY_DSN` | —（剔除网页编辑，留归 `.env`） | 是 | 空（未配置时关闭异常上报） | 隐藏（全实例异常外发去向与隐私初始化边界，见 §5.2.2） | 隐藏（全实例异常外发去向与隐私初始化边界，见 §5.2.2） | 网页隐藏此字段 | —（修改 `.env` 后重建 `backend` 容器，由 `init_sentry()` 统一初始化） | 无远程探测 |
| **B4** | `SENTRY_ENVIRONMENT` | —（剔除网页编辑，留归 `.env`） | 否 | 空 | 隐藏（随 `SENTRY_DSN` 留归 `.env`，见 §5.2.2） | 隐藏（随 `SENTRY_DSN` 留归 `.env`，见 §5.2.2） | 网页隐藏此字段 | —（修改 `.env` 后重建 `backend` 容器） | 无远程探测 |
| **B4** | `SENTRY_ORG` | —（剔除网页编辑，留归 `.env`） | 否 | 空 | 隐藏（随 `SENTRY_DSN` 留归 `.env`，见 §5.2.2） | 隐藏（随 `SENTRY_DSN` 留归 `.env`，见 §5.2.2） | 网页隐藏此字段 | —（修改 `.env` 后重建 `backend` 容器） | 无远程探测 |
| **B4** | `LANGSMITH_TRACING` | —（剔除网页编辑，留归 `.env`） | 否 | `false`（`.env` 开启时自动暂停 Google 与飞书个人日历连接器就绪态） | 隐藏（隐私停传保障与 SDK 单例修订切换边界，见 §5.2.2） | 隐藏（隐私停传保障与 SDK 单例修订切换边界，见 §5.2.2） | 网页隐藏此字段 | —（修改 `.env` 后重建 `backend` 容器） | 无远程探测 |
| **B4** | `LANGSMITH_API_KEY` | —（剔除网页编辑，留归 `.env`） | 是 | 空 | 隐藏（随 `langsmith` 组留归 `.env`，见 §5.2.2） | 隐藏（随 `langsmith` 组留归 `.env`，见 §5.2.2） | 网页隐藏此字段 | —（修改 `.env` 后重建 `backend` 容器） | 无远程探测 |
| **B4** | `LANGSMITH_PROJECT` | —（剔除网页编辑，留归 `.env`） | 否 | `langalpha` | 隐藏（随 `langsmith` 组留归 `.env`，见 §5.2.2） | 隐藏（随 `langsmith` 组留归 `.env`，见 §5.2.2） | 网页隐藏此字段 | —（修改 `.env` 后重建 `backend` 容器） | 无远程探测 |
| **B4** | `LANGSMITH_ENDPOINT` | —（剔除网页编辑，留归 `.env`） | 否 | `https://api.smith.langchain.com` | 隐藏（全实例对话轨迹与密钥去向边界，见 §5.2.2） | 隐藏（全实例对话轨迹与密钥去向边界，见 §5.2.2） | 网页隐藏此字段 | —（修改 `.env` 后重建 `backend` 容器） | 无远程探测 |

#### 5.2.2 第 2 批剔除网页编辑项（21 项）与兼容别名合并（2 项）理由汇总

为聚焦真实有效的团队应用层配置，并严守全实例外发数据目的地控制、私密会话零外泄保障、宿主机网络隔离与文件系统安全边界，第 2 批将以下 **21 项明确留归服务器 `.env` 或个人密钥库**（B2 2 项 + B3 2 项 + B4 17 项）、将 **2 项兼容别名合并至主字段**：

1. **`FIRECRAWL_BASE_URL`（B3 · 1 项留归 `.env`）**：该地址决定已保存或由运维 `.env` 锁定的 `FIRECRAWL_API_KEY*` 认证请求头及抓取请求发往何处（`src/dalton/web/firecrawl_dalton.py` 的 `request`），且运行期客户端缺乏逐跳重定向凭据剥离机制。独立核心安装直连官方默认端点 `https://api.firecrawl.dev` 即可完整使用 Firecrawl 抓取能力；自建私有 Firecrawl 服务属于容器宿主机运维拓扑，与 `E2B_DOMAIN` / `E2B_API_URL` 采用一致口径固定在服务器 `.env` 管理。
2. **`AUTOMATION_WEBHOOK_URL`、`AUTOMATION_WEBHOOK_SECRET`（B4 · 2 项留归 `.env`）**：`AUTOMATION_WEBHOOK_URL` 决定全实例所有成员自动化任务执行结果的外发目的地（`src/server/services/webhook_client.py:18`），请求链路缺乏逐跳公网校验且常见入站 Webhook 地址在路径中直接携带渠道机密令牌；独立核心安装已内置工作区结果归档与多渠道通知，无需依赖全局回调地址即可正常使用自动化能力。配套签名密钥 `AUTOMATION_WEBHOOK_SECRET` 仅服务于该回调请求，二者成对留在服务器 `.env` 维护。
3. **`SENTRY_DSN`、`SENTRY_ENVIRONMENT`、`SENTRY_ORG`（B4 · 3 项留归 `.env`）**：`SENTRY_DSN` 内含上报凭证并直接指定全实例后端异常堆栈的外发接收端，属于服务器运维级遥测底座（独立核心安装无需配置即可完整运行）；固定在服务器 `.env` 并由工作进程启动 `lifespan` 单一入口 `src/observability/sentry.py:init_sentry()` 初始化，可天然保持 `send_default_pii=False`、`include_local_variables=False`、`auto_enabling_integrations=False`、显式集成白名单及 `_before_send` 脱敏规则恒定生效。仅在 `SENTRY_DSN` 启用后才起作用的 `SENTRY_ENVIRONMENT` 与 `SENTRY_ORG` 随同组一并留归 `.env`。
4. **`LANGSMITH_TRACING`、`LANGSMITH_API_KEY`、`LANGSMITH_PROJECT`、`LANGSMITH_ENDPOINT`（B4 · 4 项留归 `.env`）**：① `LANGSMITH_ENDPOINT` 与 `LANGSMITH_API_KEY` 决定全实例对话完整提示词、工具输入输出及用户反馈的外发去向（开启追踪时还会联动暂停 **Google 日历与飞书日历**两类个人日历连接器就绪态，`src/dalton/capabilities.py:608`）；② 现行 `src/observability/langsmith_tracer.py:487-506` 在 `NonRetainingTracer` 构造失败时返回 `None`，会触发 `langchain_core` 回退构造缺少 `_personal_private` 隐私屏蔽能力的默认 `LangChainTracer`；③ `langsmith.utils`（`get_env_var`、`get_tracer_project` 的 `lru_cache`）、`langsmith.run_trees._CLIENT` 全局客户端单例以及 `src/observability/langsmith_feedback.py:36` 的 `@functools.cache` 进程级项目缓存各自独立持有状态，同时还存在 `LANGCHAIN_TRACING_V2` / `LANGSMITH_TRACING_V2` / `LANGCHAIN_TRACING` 等多层环境变量别名。在完成「隐私判断异常即强制停传 + 追踪器与反馈客户端按同一配置修订原子切换」专项改造前，第 2 批将 4 项统一留在服务器 `.env` 由运维管控。
5. **`DALTON_OPERATOR_LLM_ENDPOINTS`（B4 · 1 项留归 `.env`）**：该变量是宿主机运维授予内网私有推理地址豁免公网单播检查的底层网络信任锚点（`src/dalton/llm/egress_policy.py` 的 `core_internal` 策略）。固定在服务器 `.env` 可确保容器宿主机内网与管理员应用层权限物理分离；团队共享网关与自定义供应商统一在「设置 → 团队管理 → 模型与供应商」界面管理。
6. **`DALTON_COMPUTER_CLI_TOKENS_ENABLED`（B4 · 1 项留归 `.env`）**：在开启同事工作区共享或跨人派活的部署中，多成员可共用同一工作区沙箱，保持沙箱内 `lac1.*` 令牌关闭可确保容器内命令仅访问当前工作区资源；且从开启切回关闭需运维在宿主机执行 `scripts/dalton/revoke_computer_cli_tokens.py` 批量吊销存量令牌，留在 `.env` 配合运维流程执行最为稳妥。
7. **`E2B_DOMAIN`、`E2B_API_URL`、`E2B_SANDBOX_URL`（B4 · 3 项留归 `.env`）**：三者定义自托管私有 E2B 集群的底层控制面与数据面拓扑，且后端在调用与探测时会向该地址发送 `E2B_API_KEY`。将其固定在服务器 `.env` 可确保云沙箱平台密钥始终只发往运维锁定的官方或授信集群地址，网页仅收纳 `E2B_API_KEY` 本身。
8. **`DAYTONA_SECRET_NAMESPACE`、`E2B_SECRET_NAMESPACE`、`SEARCH_PROVIDER_MIN_TIER`（B4 2 项 + B3 1 项 · 留归 `.env`）**：`DAYTONA_SECRET_NAMESPACE` 与 `E2B_SECRET_NAMESPACE` 由部署运维管理——当部署在配置中声明 `sandbox.platform_secrets` 时（含自托管模式经 `apply.py:_mint_namespaces` 初始化的场景），云沙箱提供商按该命名空间在同一云账号下隔离并绑定云端 Secret 句柄，命名空间一旦建立须保持固定以维持存量句柄稳定，归口部署运维在服务器 `.env` 管理；`SEARCH_PROVIDER_MIN_TIER` 则供上游 `HOST_MODE=platform` 多租户套餐档位门禁使用，同样留在 `.env`。
9. **`APNS_PRIVATE_KEY_PATH`（B4 · 1 项留归 `.env`）**：网页端统一通过多行密文框直接录入内联私钥 `APNS_PRIVATE_KEY` 以隔离宿主机文件系统路径读取面；若运维已在 `.env` 配置 `APNS_PRIVATE_KEY_PATH`，网页 `apns` 组自动识别为环境变量只读锁定，并原样保留 `src/server/services/push/config.py:37` 按需读取该私钥文件的既有行为。
10. **`ALPHA_VANTAGE_API_KEY`（B2 · 1 项留归 `.env`）**：全仓 `src/` 与内置 `plugins/` 当前无读取该变量的内置数据源客户端，省去网页空置输入框可确保管理面板每一项配置均有明确生效路径；用户自装第三方插件直接通过「插件 → 密钥」个人密钥库注入。
11. **`X_BEARER_TOKEN`（B2 · 1 项归口个人密钥库）**：`plugins/alternative_data/mcp.json` 默认 `env: {}` 主路径通过个人 Vault（`vault.get("X_BEARER_TOKEN")`）读取当前成员个人令牌（Everflow 对话内 `x_search` 另走平台 `xai-oauth` 通道），同时内置 `plugins/alternative_data/x_mcp_server.py:136` 仍保留对宿主机运维显式配置的 `X_BEARER_TOKEN` 环境变量回退兼容，成员日常按需在「插件 → 密钥」维护即可。
12. **`EDGAR_IDENTITY`、`DALTON_SEC_USER_AGENT`（B2 · 2 项合并至 `SEC_USER_AGENT`）**：与主字段表达同一份 SEC 合规身份（连同内部数据任务别名 `DALTON_DATA_TASK_SEC_USER_AGENT` 一并纳入锁定与回退解析链，保持 `SEC_USER_AGENT > EDGAR_IDENTITY > DALTON_SEC_USER_AGENT > DALTON_DATA_TASK_SEC_USER_AGENT` 兼容优先级），网页收敛为单一 `SEC_USER_AGENT` 输入框并在页面、后端、数据任务容器与沙箱同步写入同一解析值。

#### 5.2.3 研究总监（CoS）设置覆盖核对与注册表对齐规范

对照线上研究总监智能体参考表 `plugins/langalpha_service/skills/langalpha-doc/references/settings-map.md`（由 `src/ptc_agent/agent/prompts/templates/components/chief_of_staff.md.j2:61` 挂载）以及并行开发分支（lane 111）声明式设置注册表 `src/dalton/settings_registry.yaml` 的排除登记结构，**第 2 批开放的全部 26 个网页字段/密钥池对研究总监统一保持只读页面指引边界（目标登记格式沿用 `cos: excluded:<原因>`，统一写为 `cos: excluded:admin_session_only`）**。由于 `/api/v1/dalton/deployment-settings` 严格要求人类管理员网页登录会话（`AdminSessionUserId`），本批研究总监专注于**向用户说明具体配置卡片位置、提供管理页直达链接 `/settings?tab=deploymentCredentials`，并提醒用户直接在网页录入密钥以保持会话记录洁净**：

1. **会话级人类管理员鉴权**：部署级设置接口受 `require_deployment_admin_session` 保护，研究总监工具调用运行于智能体上下文，由人类管理员本人在浏览器页面确认提交。
2. **全实例共享影响面隔离**：第 2 批各项控制全团队共享的金融行情、联网搜索、工作区沙箱底座、每日费用门禁、跨区协作开关及外部扩展，归属部署级管理范畴。
3. **机密全程驻留安全通道**：所有敏感外部密钥仅通过管理员 HTTPS 表单与请求头传输，研究总监引导管理员跳转网页填写，保持聊天记录与 LangGraph 检查点零明文密钥。
4. **乐观锁修订与审计归责**：每次变更均在网页携带 `expected_revision` 提交并记录真实管理员 `actor_user_id` 与来源 IP。

**第 2 批 26 个网页可编辑项的研究总监目标登记契约与页面指引表**：

| 序号 | 网页可改项（变量名 / 密钥池） | 所属面板分区与适用形态（`profiles`） | `settings_registry.yaml` 目标登记契约（步骤 2b 同步写入） | 研究总监对用户的标准位置说明与链接指引 |
|---:|---|---|---|---|
| 1 | `SEC_USER_AGENT` | 公开金融与 SEC（`market_sec` · `[core, everflow]`） | `cos: excluded:admin_session_only` | 指引管理员前往「设置 → 团队管理 → 集成凭据 → 公开金融市场与 SEC 合规身份」填写，并附链接 `/settings?tab=deploymentCredentials` |
| 2 | `FMP_API_KEY` | 公开金融与 SEC（`market_sec` · `[core, everflow]`） | `cos: excluded:admin_session_only` | 指引管理员前往同卡片录入密钥并点击「测试连通性」（附 `/settings?tab=deploymentCredentials`），提醒直接在网页密码框填写 |
| 3 | `TAVILY_API_KEY` | 网页搜索与抓取（`web_search` · `[core, everflow]`） | `cos: excluded:admin_session_only` | 指引管理员前往「集成凭据 → 网页搜索与抓取」配置并附 `/settings?tab=deploymentCredentials`（个人首选搜索引擎可在「设置 → 对话与助手」切换） |
| 4 | `SERPER_API_KEY` | 网页搜索与抓取（`web_search` · `[core, everflow]`） | `cos: excluded:admin_session_only` | 指引管理员前往「集成凭据 → 网页搜索与抓取」配置并附 `/settings?tab=deploymentCredentials` |
| 5 | `EXA_API_KEY` | 网页搜索与抓取（`web_search` · `[core, everflow]`） | `cos: excluded:admin_session_only` | 指引管理员前往「集成凭据 → 网页搜索与抓取」配置并附 `/settings?tab=deploymentCredentials` |
| 6 | `BOCHA_API_KEY` | 网页搜索与抓取（`web_search` · `[core, everflow]`） | `cos: excluded:admin_session_only` | 指引管理员前往「集成凭据 → 网页搜索与抓取」配置并附 `/settings?tab=deploymentCredentials` |
| 7 | `PARALLEL_API_KEY` | 网页搜索与抓取（`web_search` · `[core, everflow]`） | `cos: excluded:admin_session_only` | 指引管理员前往「集成凭据 → 网页搜索与抓取」配置并附 `/settings?tab=deploymentCredentials` |
| 8 | `FIRECRAWL_API_KEY`（动态池 `firecrawl_keys`） | 网页搜索与抓取（`web_search` · `[core, everflow]`） | `cos: excluded:admin_session_only` | 指引管理员前往「集成凭据 → 网页搜索与抓取」的 Firecrawl 密钥池增删轮换槽位，并附 `/settings?tab=deploymentCredentials` |
| 9 | `SANDBOX_PROVIDER` | 代码沙箱底座（`sandbox` · `[core, everflow]`） | `cos: excluded:admin_session_only` | 指引管理员前往「集成凭据 → 代码执行沙箱底座」切换默认提供商（说明切换将改变新建工作区计算机的运行位置，存量计算机保持原底座），并附 `/settings?tab=deploymentCredentials` |
| 10 | `DAYTONA_API_KEY` | 代码沙箱底座（`sandbox` · `[core, everflow]`） | `cos: excluded:admin_session_only` | 指引管理员前往「集成凭据 → 代码执行沙箱底座」录入并探测密钥，附 `/settings?tab=deploymentCredentials` |
| 11 | `E2B_API_KEY` | 代码沙箱底座（`sandbox` · `[core, everflow]`） | `cos: excluded:admin_session_only` | 指引管理员前往「集成凭据 → 代码执行沙箱底座」录入并探测密钥，附 `/settings?tab=deploymentCredentials` |
| 12 | `BRAND_NAME` | 品牌与团队策略（`general_policy` · `[core, everflow]`） | `cos: excluded:admin_session_only` | 指引管理员前往「集成凭据 → 部署品牌、团队策略与协作开关」修改（说明后端能力与分享载荷立即更新，主界面品牌于第 4 批运行期切换或经 `VITE_BRAND_NAME` 重新构建 `edge` 镜像），附 `/settings?tab=deploymentCredentials` |
| 13 | `DALTON_TIMEZONE` | 品牌与团队策略（`general_policy` · `[core, everflow]`） | `cos: excluded:admin_session_only` | 个人显示时区可代改 `user.json`；修改部署默认业务与日切时区指引管理员前往「集成凭据 → 部署品牌、团队策略与协作开关」（`/settings?tab=deploymentCredentials`） |
| 14 | `DALTON_INVITE_EMAIL_DOMAIN` | 品牌与团队策略（`general_policy` · `[core]`） | `cos: excluded:admin_session_only` | 独立核心安装下指引管理员前往「集成凭据 → 部署品牌、团队策略与协作开关」修改默认内部邮箱后缀，附 `/settings?tab=deploymentCredentials` |
| 15 | `DALTON_DISABLED_PROVIDERS` | 品牌与团队策略（`general_policy` · `[core, everflow]`） | `cos: excluded:admin_session_only` | 指引管理员前往「集成凭据 → 部署品牌、团队策略与协作开关」调整全局供应商熔断列表，附 `/settings?tab=deploymentCredentials` |
| 16 | `DALTON_ASSIST_FALLBACK_MODEL` | 品牌与团队策略（`general_policy` · `[core, everflow]`） | `cos: excluded:admin_session_only` | 指引管理员前往「集成凭据 → 部署品牌、团队策略与协作开关」维护辅助任务兜底模型，附 `/settings?tab=deploymentCredentials` |
| 17 | `DALTON_BUDGET_GATE` | 品牌与团队策略（`general_policy` · `[core, everflow]`） | `cos: excluded:admin_session_only` | 个人预算见「设置 → 用量与预算」；团队每日费用硬门禁开关指引管理员前往「集成凭据 → 部署品牌、团队策略与协作开关」（`/settings?tab=deploymentCredentials`） |
| 18 | `DALTON_ARTIFACT_PUBLISHING_ENABLED` | 品牌与团队策略（`general_policy` · `[core, everflow]`） | `cos: excluded:admin_session_only` | 指引管理员前往「集成凭据 → 部署品牌、团队策略与协作开关」切换产物发布与划词评论总开关，附 `/settings?tab=deploymentCredentials` |
| 19 | `DALTON_CAP_COLLEAGUE_SHARING` | 品牌与团队策略（`general_policy` · `[core, everflow]`） | `cos: excluded:admin_session_only` | 指引管理员前往「集成凭据 → 部署品牌、团队策略与协作开关」切换同事工作区共享能力，附 `/settings?tab=deploymentCredentials` |
| 20 | `DALTON_COLLEAGUE_DISPATCH_ENABLED` | 品牌与团队策略（`general_policy` · `[core, everflow]`） | `cos: excluded:admin_session_only` | 指引管理员在开启同事工作区共享后，于「集成凭据 → 部署品牌、团队策略与协作开关」启用跨区派活，附 `/settings?tab=deploymentCredentials` |
| 21 | `PLUGIN_MARKETPLACE_URL` | 插件市场与移动推送（`extensions_push` · `[core, everflow]`） | `cos: excluded:admin_session_only` | 指引管理员前往「集成凭据 → 外部插件市场与移动推送」配置目录仓库地址，附 `/settings?tab=deploymentCredentials` |
| 22 | `PLUGIN_MARKETPLACE_TOKEN` | 插件市场与移动推送（`extensions_push` · `[core, everflow]`） | `cos: excluded:admin_session_only` | 指引管理员前往同卡片录入私有仓库只读令牌并点击探测，附 `/settings?tab=deploymentCredentials` |
| 23 | `APNS_KEY_ID` | 插件市场与移动推送（`extensions_push` · `[core, everflow]`） | `cos: excluded:admin_session_only` | 指引管理员前往「集成凭据 → 外部插件市场与移动推送」展开移动推送分组整组填写 APNs 四项配置，附 `/settings?tab=deploymentCredentials` |
| 24 | `APNS_TEAM_ID` | 插件市场与移动推送（`extensions_push` · `[core, everflow]`） | `cos: excluded:admin_session_only` | 同上，指引管理员前往同卡片整组维护并附 `/settings?tab=deploymentCredentials` |
| 25 | `APNS_PRIVATE_KEY` | 插件市场与移动推送（`extensions_push` · `[core, everflow]`） | `cos: excluded:admin_session_only` | 同上，提醒管理员直接在网页多行密文框粘贴 `.p8` 私钥并附 `/settings?tab=deploymentCredentials` |
| 26 | `APNS_BUNDLE_IDS` | 插件市场与移动推送（`extensions_push` · `[core, everflow]`） | `cos: excluded:admin_session_only` | 同上，指引管理员前往同卡片维护允许推送的客户端 Bundle ID 列表并附 `/settings?tab=deploymentCredentials` |

> **与 lane 111 `src/dalton/settings_registry.yaml` 对齐更新规则（纳入步骤 2b）**：① 在 `plugins/langalpha_service/skills/langalpha-doc/references/settings-map.md` 第一节补入「部署级集成凭据与团队全局开关」词条（标注 `**否（管理员专用）。** 仅管理员可在「设置 → 团队管理 → 集成凭据」（/settings?tab=deploymentCredentials）维护；提醒用户直接在管理页面录入密钥`）；② 同步更新 `src/dalton/settings_registry.yaml`——全部 26 个网页开放项（及当时第 1 批的 6 项凭据，B1 后续补齐 4 项个人连接器开关后现共 10 项）统一采用 `cos: excluded:admin_session_only`（沿用 lane 111 `cos: excluded:<原因>` 语法），将注册表中既有部署级条目原先指向旧 `.env` 或上游 `Server` 设置页的入口路径统一更新为 **「设置 → 团队管理 → 集成凭据」（`/settings?tab=deploymentCredentials`）**，并将原先仅标注 `[core]` 的双形态共用项（共 25 项）统一补齐为 `profiles: [core, everflow]`（仅 `DALTON_INVITE_EMAIL_DOMAIN` 保持 `profiles: [core]`），由单测交叉核验 `DaltonDeploymentFieldSpec` 与 `settings_registry.yaml` 的字段集合、入口路径及 `profiles` 一致。

#### 5.2.4 开发步骤拆分（2 个独立可审查可测的文件级步骤 · 零 DDL 迁移 / 预留空号 `d065`）

- **数据库迁移评估结论**：当前 Dalton 迁移链最新头版本为 `src/dalton/migrations/versions/d064_user_integrations.py`（`revision = "d064"`）。第 1 批迁移 `d063_deployment_settings_audit.py` 已建妥 `dalton_deployment_settings_meta`、`dalton_deployment_settings_audit` 与 `dalton_sandbox_feishu_vault_scrub` 三张表，且上游 `148_deployment_settings.py` 的逐键密文表 `deployment_settings(name, value, updated_at)` 原生支持第 2 批全部单键、`boolean_one` 开关及 `FIRECRAWL_API_KEY` + `FIRECRAWL_API_KEY_2…16` 动态编号行。**第 2 批零 DDL 迁移即可完整落地**；后续新增迁移预留空号 **`d065`**（`down_revision = "d064"`）。
- **两步独立交付与平滑上线准则**：收窄沙箱运行期热下发后，实施工作收敛为 **`步骤 2a（后端与存储） → 步骤 2b（管理页面与升级说明）`** 两步，每步均可独立代码审查、独立测试验收与独立上线回退。所有触及上游目录的文件均标注 `DALTON-HOOK(deployment-credentials)` 并通过 `check_hooks.sh --strict` 门禁。

1. **步骤 2a：后端与存储（字段目录与统一 `DEFAULT_MAX_BATCH`、成组加密读写、云沙箱全量开放提供商保护、10 类探测与后端消费者热刷新）**
   - **涉及文件**：
     - `src/dalton/deployment_credentials/{catalog,snapshot,store,probes,hooks,router}.py`（在 `catalog.py` 定义统一批次常量 `DEFAULT_MAX_BATCH: BatchNumber = 1`，由目录投影 `merge_dalton_key_specs`、数据库保存行读取过滤、存储校验 `store.py`、探测 `probes.py` 与路由 `router.py` 共用，注册第 2 批 26 个网页开放项与 `batch=2`，单测通过切换该常量验证第 2 批完整链路；将纯后端第 2 批敏感凭据［5 类搜索密钥、全部 `FIRECRAWL_API_KEY*` 槽位、`DAYTONA_API_KEY`、`E2B_API_KEY`、`PLUGIN_MARKETPLACE_TOKEN`、`APNS_PRIVATE_KEY`］纳入 `DEPLOYMENT_SECRET_ENV_NAMES`，`FMP_API_KEY` 保持在 `DEPLOYMENT_SECRET_ENV_NAMES` 与 `SERVER_ONLY_CREDENTIAL_ENV_NAMES` 之外以维持现状沙箱可见性与按值过滤；实现 `resolve_firecrawl_key_pool()`［统一按去空白非空环境值判定整池锁定，`source="env"` 原样保留 `> 16` 连续槽位，网页写入上限 16 槽］、`key_pools` 独占网页写入［`PUT.values` 传入主槽或编号槽返回 `422 use_key_pools_field`］与持锁 `keep_slot` 核验/紧凑重编号/尾部 `> m` 删除；在保存事务内基于合并环境复用运行期 `create_sandbox_config` / `creatable_providers()` / `validate_sandbox_api_keys()` 校验全部可创建云提供商［覆盖生效默认提供商及 YAML `sandbox.offered_providers` 显式开放提供商，零实例同样校验，缺密钥返回 `422 active_sandbox_provider_key_required`］，并在 `computers` 表存在对应存量实例时要求 `confirm_cloud_key_rotation: true`［缺失返回 `409 cloud_computers_reconnect_at_risk` 及 `affected_computers`，`GET` 返回 `required_cloud_providers` 与 `existing_cloud_computer_counts`］；实现 `get_marketplace_credentials() -> MarketplaceCredentialSnapshot(revision, url, token)`，限定 `PLUGIN_MARKETPLACE_URL` 为纯净 `https://` 且无 `userinfo`、无查询参数、无片段标识［分别返回 `422 url_contains_userinfo` 或 `422 invalid_marketplace_url`］及改地址重填令牌校验，异常日志仅记主机名；实现 `DALTON_COLLEAGUE_DISPATCH_ENABLED` 写入期 `CapabilityId.COLLEAGUE_SHARING` 校验；`probes.py` 共用 `DEFAULT_MAX_BATCH` 与形态校验、对 `source="saved"` 探测强制核验 `expected_revision`，补齐 `fmp` 非空数组与 `bocha` `code == 200` 响应体校验，并新增同修订 `plugin_marketplace` 探测）；
     - `src/server/services/setup_settings/{apply,catalog,environment,key_test}.py`（带 `DALTON-HOOK(deployment-credentials)`：`apply.py` 在 `load_at_boot()` 与 `refresh()` 完成 `export(rows)` + `commit_dalton_snapshot()` 后、**调用 `_rebuild_config()` 展开 `mcp.json` 之前**执行 `changed |= sync_sec_identity_env()`；当 `DEFAULT_MAX_BATCH >= 2` 时投影 `FIRECRAWL_API_KEY_2…16` 隐藏 `KeySpec`，`take_snapshot()` 完整采集启动环境中的已注册键、兼容别名与更高编号 `FIRECRAWL_API_KEY_k`；`effective_values(rows)` 按 `batch <= DEFAULT_MAX_BATCH` 过滤数据库保存行并接入 `firecrawl_keys` 去空白非空整池取值与 `sec_identity` 四别名 / `APNS_PRIVATE_KEY_PATH` 锁定检测；`key_test.py` 导出只读探测端点规格）；
     - `src/dalton/web/firecrawl_dalton.py`（`load_firecrawl_api_keys()` 委托 `resolve_firecrawl_key_pool()` 读取当前单一生效来源密钥池，保持断号截停、超 16 槽环境兼容与保序去重）；
     - `src/data_client/fmp/{__init__,fmp_client,data_source}.py`、`src/data_client/{market_data_provider,registry}.py`、`src/server/app/{calendar,market_data}.py`、`src/tools/sec/earnings_call.py`、`src/dalton/coverage/service.py`、`src/dalton/watchlist/consensus.py`（带 `DALTON-HOOK(deployment-credentials)`：`fmp_client.py` 按 `key_fp = fmp_key_fingerprint(api_key)` 隔离内存缓存键与 Redis 每日配额熔断键 `fmp:quota_exhausted:{key_fp}`，`quota_marker_reset(key_fp=None)` 默认由 `resolve_fmp_api_key()` 计算指纹以适配 `market_data_provider.py:398` 无参预检并保证与 `FMPDataSource` 客户端指纹一致，`retire()` 清空内存缓存、跳过退役在途写回并将退役实例上的新请求转交 `get_fmp_client()`；`resolve_fmp_api_key()` 统一后端各调用方与 `registry.py:_fmp_available()` 读取 `get_credential_group("fmp")`，沙箱子进程回退 `os.getenv("FMP_API_KEY")`）；
     - `src/dalton/sec_identity.py`、`plugins/dalton_sec/mcp.json`、`src/dalton/autonomy/probes/sec.py`、`src/dalton/data_jobs/task_config.py`、`src/tools/sec/edgar.py`（带 `DALTON-HOOK(deployment-credentials)`）、`src/server/app/sec_proxy.py`（带 `DALTON-HOOK(deployment-credentials)`）、`plugins/dalton_sec/dalton_sec_mcp_server.py`（`resolve_sec_user_agent()` 基于冻结启动快照 `_at_start` 与已提交 `_active_snapshot.values` 求值，保持 `DEFAULT_SEC_USER_AGENT = "DaltonResearch sec-contact@example.com"` 与四别名优先级；移除 `edgar.py:46` 导入期写环境逻辑；`task_config.py:collect_container_data_task_env()` 同步填充转发的全部 4 个 SEC 键；`plugins/dalton_sec/mcp.json` 并列声明 `SEC_USER_AGENT` 与 `EDGAR_IDENTITY` 传入沙箱）；
     - `src/dalton/settings.py`、`src/ptc_agent/core/sandbox/platform_secrets.py`（带 `DALTON-HOOK(deployment-credentials)`）、`src/server/services/push/{apns,notify,config}.py`（带 `DALTON-HOOK(deployment-credentials)`）、`src/server/services/plugins/{marketplace,fetch,source}.py`（带 `DALTON-HOOK(deployment-credentials)`）、`agent_config.core.yaml`（纯后端第 2 批密钥并入 `SERVER_ONLY_CREDENTIAL_ENV_NAMES` 并在 `resolve_platform_secrets()` 同步拦截源变量与目标键，`FMP_API_KEY` 保持在外；`is_colleague_dispatch_enabled()` 叠加 `has_capability(CapabilityId.COLLEAGUE_SHARING)`；双形态支持 `DALTON_TIMEZONE` 覆盖并清缓存；`ApnsClient` 实现 `_retired` + `_in_flight` 退役排空与排队请求转交新客户端/清钥终止机制，保留 `APNS_PRIVATE_KEY_PATH` 按需读文件；`marketplace.py`、`source.py` 与 `fetch.py` 入口单次捕获并传递同一 `MarketplaceCredentialSnapshot` 快照，缓存键升级为 `r{revision}:{url}`，`marketplace.py` 失败日志仅记录主机名；`agent_config.core.yaml` 将 `fetch_chain` 对齐为 `["inhouse", "firecrawl"]`）；
     - 测试文件：更新 `tests/unit/dalton/test_deployment_credentials_api.py`、`tests/unit/dalton/test_deployment_credentials_env_inventory.py`（固化 648 项全仓对账断言：基线 461 项［A/B/C/D 220/118/95/27］+ §1.7 增量 188 项［A 类 +38、C 类 +150］）、`tests/unit/dalton/test_data_assets_versioned.py`、`tests/unit/dalton/test_sandbox_feishu_vault_isolation.py`、`tests/unit/server/services/setup_settings/test_setup_settings.py`、`tests/unit/data_client/test_market_data_provider.py`（及 FMP 客户端测试）、`tests/unit/tools/web/test_firecrawl_failover.py`、`tests/unit/server/services/push/test_apns.py`、`tests/unit/server/app/test_push_devices.py`、`tests/unit/server/services/test_plugin_marketplace.py`、`tests/unit/server/services/test_plugin_fetch_redirects.py`；新增 `tests/unit/dalton/test_sec_identity.py`〔新增〕、`tests/unit/dalton/test_budget_gate.py`〔新增〕。
   - **本步上线后的行为与回退**：
     - **上线后行为**：`DEFAULT_MAX_BATCH` 保持为 `1`（目录投影、数据库保存行读取、`GET`、`PUT` 与 `/test` 仅开放第 1 批字段）；已在 `.env` 配置 `FMP_API_KEY` 的安装中，后端与沙箱内置 `price_data` / `fundamentals` / `macro` 原样运行；未配 `FMP_API_KEY` 的安装自动使用免密钥 `yfinance`；旧 `.env` 配置的 `FIRECRAWL_API_KEY*`（含空占位值忽略与 `> 16` 连续槽完整保留）、`SEC_*`、`APNS_*`、`PLUGIN_MARKETPLACE_*` 全部兼容生效。
     - **回退方式**：纯代码回滚（零数据库结构变更、零 `.env` 改动、零沙箱文件契约变更，回退后既有 `.env` 与第 1 批数据原样运行）。
   - **独立审查与测试验收**：
     - `bash scripts/dalton/check_hooks.sh --strict`
     - `uv run ruff check --select E402,F821,F841,F811,F401 src/dalton/deployment_credentials src/dalton/sec_identity.py src/dalton/data_jobs/task_config.py src/dalton/settings.py src/data_client src/ptc_agent/core/sandbox/platform_secrets.py src/tools/web/providers/firecrawl.py src/server/services/setup_settings src/server/services/push src/server/services/plugins tests/unit/dalton`
     - `uv run pytest tests/unit/dalton/test_deployment_credentials_api.py tests/unit/dalton/test_deployment_credentials_env_inventory.py tests/unit/dalton/test_sec_identity.py tests/unit/dalton/test_budget_gate.py tests/unit/dalton/test_data_assets_versioned.py tests/unit/dalton/test_sandbox_feishu_vault_isolation.py tests/unit/server/services/setup_settings/test_setup_settings.py tests/unit/data_client/test_market_data_provider.py tests/unit/tools/web/test_firecrawl_failover.py tests/unit/server/services/push/test_apns.py tests/unit/server/app/test_push_devices.py tests/unit/server/services/test_plugin_marketplace.py tests/unit/server/services/test_plugin_fetch_redirects.py -v --tb=short`
     - 重点核验：① `.env` 与网页保存两种来源下 `FMP_API_KEY` 在新建/重建沙箱中均保持 `price_data.enabled is True` 且纯后端密钥被过滤，后端 `market_data_provider.py` 无参 `quota_marker_reset()` 与 `FMPClient` 共用同一密钥指纹，退役实例在途请求跳过缓存写回且新请求转交新客户端，旧钥 `429` 后换钥立即命中新配额桶；② 默认 `docker`、YAML `offered_providers: ["e2b"]` 且存量实例数为 `0` 时清除 `E2B_API_KEY` 返回 `422 active_sandbox_provider_key_required`，存在存量云电脑时换钥缺省确认标记返回 `409 cloud_computers_reconnect_at_risk`；③ `PLUGIN_MARKETPLACE_URL` 拦截 `http://`、`userinfo`、查询参数与片段，目录响应保持纯净地址且失败日志仅含主机名；④ SEC 别名生效、换值与清除在 `_rebuild_config()` 前完成派生同步，`dalton_sec` MCP 配置与 `task_config.py` 同时持有同值 `SEC_USER_AGENT` 与 `EDGAR_IDENTITY`；⑤ `firecrawl_keys` 整池规则、预算个人时区优先、`ApnsClient` 退役切换，以及 `DEFAULT_MAX_BATCH=1` 单独发布、`DEFAULT_MAX_BATCH=2` 开放、库内已存第 2 批数据时切回 `DEFAULT_MAX_BATCH=1` 静默隔离全部通过。

2. **步骤 2b：管理页面与升级说明（切换 `DEFAULT_MAX_BATCH=2`、前端卡片与「管理计算机」入口、研究总监注册表对齐及升级解锁与回退保护）**
   - **涉及文件**：
     - `src/dalton/deployment_credentials/catalog.py`（将单一共享常量 `DEFAULT_MAX_BATCH` 由 `1` 切换为 `2`，一次性同步放开目录投影、数据库保存行加载、存储校验、`GET`、`PUT` 与 `/test` 的第 2 批全部 26 项读写与 10 类探测）；
     - `web/src/lib/dalton/deploymentCredentials.ts`（扩展 `secret_list`、`rebuild_edge`、`new_sandbox`、`sandbox_hint`、`key_pools`、`locked_by_env_key`、`pool_warning`、`required_cloud_providers`、`existing_cloud_computer_counts`、`confirm_url_rebind`、`confirm_cloud_key_rotation`、探测 `expected_revision` / `slot` 与第 2 批 10 类 `ProbeTarget` 类型及请求封装）；
     - `web/src/pages/Settings/panels/dalton/DaltonDeploymentCredentialsPanel.tsx` 及子组件 `web/src/pages/Settings/panels/dalton/components/FirecrawlKeyPoolField.tsx`〔新增〕（渲染卡片 A–E；卡片 A 展示「保存后在后端立即生效；新建或重新创建的工作区电脑使用新密钥」说明与调用 `openComputersPanel({ view: 'list' })` 的 **「管理计算机」** 操作入口［新建计算机或通过「更改规格」重新创建电脑］；卡片 B 渲染 `secret_list` 密钥池控件［支持网页 16 槽编辑、旧环境 `> 16` 槽只读展示及携带页面 `revision` 的逐槽探测］与搜索服务商双状态徽标；卡片 C 渲染 `SANDBOX_PROVIDER` 改变新建计算机运行位置说明、`required_cloud_providers` 命中［含默认提供商与 YAML 开放提供商］时的清除置灰说明及存量云电脑换钥重连确认弹窗；卡片 D 渲染 `BRAND_NAME` 第 4 批主界面切换/`VITE_BRAND_NAME` 构建说明、`DALTON_TIMEZONE` 默认时区预算日切重算与已存预算时区优先提示、`DALTON_COLLEAGUE_DISPATCH_ENABLED` 前置能力置灰；卡片 E 渲染 `plugin_marketplace` 纯净 HTTPS 校验提示、改地址重填令牌确认弹窗与 `apns` 折叠组；统一调用 `useCapabilities()` 的 `profile` 与 `capabilities`）；
     - `web/src/locales/settings/{zh-CN,en-US}.json`（在懒加载设置命名空间补齐第 2 批中英文文案、来源锁定指引、「管理计算机」及更改规格重建说明与云密钥保护提示）；
     - `src/dalton/settings_registry.yaml`（对齐 lane 111 现有注册表结构：更新既有部署级条目的设置入口为 `/settings?tab=deploymentCredentials`、统一登记 `cos: excluded:admin_session_only`，并将 25 项双形态共用字段的 `profiles` 补齐为 `[core, everflow]`、`DALTON_INVITE_EMAIL_DOMAIN` 保持 `[core]`）与 `plugins/langalpha_service/skills/langalpha-doc/references/settings-map.md`；
     - `docker-compose.core.yml`（移除第 210 行 `SANDBOX_PROVIDER: ${SANDBOX_PROVIDER:-docker}` 默认注入）、`.env.core.example`、`scripts/standalone/init.sh`（新装省去默认写入 `SANDBOX_PROVIDER`、`BRAND_NAME`、`VITE_BRAND_NAME`、`DALTON_TIMEZONE` 与回环默认 `DALTON_INVITE_EMAIL_DOMAIN`，安装器生成的默认项标注 `# generated-by: dalton-init-default`）与 **`scripts/standalone/upgrade.sh`**（默认仅自动释放带 `# generated-by: dalton-init-default` 标记的安装器生成条目，原样保留无标记的运维配置及全部既有 `DALTON_INVITE_EMAIL_DOMAIN`，新增显式可选参数 `--unlock-web-settings` 供运维解除 `SANDBOX_PROVIDER` / `BRAND_NAME` / `VITE_BRAND_NAME` / `DALTON_TIMEZONE` 锁定；解锁修改 `.env` 前先写入 `0600` 权限的 `.upgrade-backup/.env.pre-unlock-<timestamp>` 备份，并在升级中途异常中止触发 `restore_pre_upgrade_files_and_images()` 时自动还原该 `.env` 解锁变更）；
     - `docs-site/src/content/docs/get-started/admin-integrations.mdx`、`docs/dalton/dev-guide/STANDALONE-DEPLOY.md`（同步第 2 批管理员网页指南、新建或「更改规格」重新创建电脑生效说明、第 4 批前静态构建 `VITE_BRAND_NAME` 指引、升级回退恢复已解锁 `.env` 项指引，并刷新 `docs_site_everflow_sha256.json`）；
     - 测试文件：更新 `web/src/pages/Settings/panels/dalton/__tests__/DaltonDeploymentCredentialsPanel.test.tsx`、`web/src/locales/__tests__/keys.test.ts`、`web/src/pages/Settings/__tests__/sections.capabilities.test.ts`、`tests/unit/dalton/test_standalone_upgrade.py`、`tests/unit/dalton/test_b3_part2_content_coverage_share_docs.py`，并新增/扩展 `tests/unit/dalton/test_settings_registry.py`（核验 `settings_registry.yaml` 与 `DaltonDeploymentFieldSpec` 的键名、`/settings?tab=deploymentCredentials` 入口、`cos: excluded:admin_session_only` 及 `profiles` 一致）。
   - **本步上线后的行为与回退**：
     - **上线后行为**：管理员可在「设置 → 团队管理 → 集成凭据」直接维护与探测第 2 批全部 26 项配置，并通过卡片 A 的「管理计算机」入口打开计算机管理弹窗执行新建计算机或「更改规格」重新创建电脑；已在 `.env` 配置任意项（如 `FMP_API_KEY`、主动锁定的 `SANDBOX_PROVIDER=docker` 或既有 `DALTON_INVITE_EMAIL_DOMAIN`）的存量安装保持蓝色只读锁定与原有运行行为。
     - **回退方式**：① 回滚步骤 2b 代码（将 `catalog.py:DEFAULT_MAX_BATCH` 切回 `1` 并回退前端、编排与文档改动），管理界面、目录投影与数据库保存行读取同步恢复为仅启用第 1 批字段，已写入 `deployment_settings` 的第 2 批数据行在库内保持静默，步骤 2a 的后端消费者继续稳定运行；② **已解除锁定的 `.env` 项回退说明**：升级脚本中途失败回滚时由 `restore_pre_upgrade_files_and_images()` 自动从 `.env.pre-unlock` 还原 `.env`；若在升级成功完成后人工回退至旧版本，由于文件快照回退默认保留当前 `.env`，运维需从升级前备份（`backups/` 或 `.upgrade-backup/.env.pre-unlock*`）将升级期间已自动释放或经 `--unlock-web-settings` 解除锁定的 `.env` 项（`SANDBOX_PROVIDER`、`BRAND_NAME`、`VITE_BRAND_NAME`、`DALTON_TIMEZONE`）补回 `.env`，随后执行 `docker compose up -d backend edge` 重建容器以恢复原有环境配置。
   - **独立审查与测试验收**：
     - `cd web && pnpm typecheck && pnpm test src/pages/Settings/ src/locales/__tests__/keys.test.ts && VITE_HOST_MODE=platform VITE_SUPABASE_URL=https://example.supabase.co VITE_SUPABASE_PUBLISHABLE_KEY=sb_publishable_test pnpm build`（执行 `check-critical-path.mjs` 硬性校验首屏关键包体积预算与懒加载命名空间完整性）；
     - `uv run pytest tests/unit/dalton/test_standalone_upgrade.py tests/unit/dalton/test_settings_registry.py tests/unit/dalton/test_b3_part2_content_coverage_share_docs.py tests/unit/dalton/test_deployment_credentials_api.py -v --tb=short`（验证前端「管理计算机」唤起 `openComputersPanel({ view: 'list' })`、`required_cloud_providers` 清除置灰与存量云电脑换钥确认弹窗、`settings_registry.yaml` 条目与双形态 `profiles` 对齐，以及 `upgrade.sh` 仅自动释放带安装器标记项、`--unlock-web-settings` 显式解锁与升级中止自动恢复 `.env.pre-unlock` 行为）。

### 第 3 批（可直接开发）：渠道机器人凭据、飞书 Vault 迁移与网关启动拉取（B5 共 18 项：网页开放 16 项、留归环境 2 项）

#### 5.3.1 定稿范围与简化契约

1. **开放范围与形态门禁**：B5 共 18 项中，网页开放 **16 项**——4 个渠道能力三态开关（`DALTON_CAP_CHANNEL_GATEWAY`、`DALTON_CAP_CHANNEL_FEISHU`、`DALTON_CAP_CHANNEL_DISCORD`、`DALTON_CAP_CHANNEL_WEIXIN`）、2 个纯后端运行期参数（`FEISHU_SEND_CARD_TIMEOUT_S` 浮点 `1..300`、`DALTON_WEIXIN_MAX_CONCURRENT_ACCOUNTS` 整数 `1..5000`）、2 个 Discord 凭据（`DALTON_DISCORD_BOT_TOKEN`、`DALTON_DISCORD_APPLICATION_ID`）及 8 个网关运行期开关与前端根地址（`WEB_BASE_URL`、`DALTON_FEISHU_ENABLED`、`DALTON_DISCORD_ENABLED`、`DALTON_WEIXIN_ENABLED`、`DALTON_STATUS_FEEDBACK_ENABLED` 及三渠道进度子开关）。因独立核心版当前已裁剪 `integrations/dalton-channel-gateway/`（见 `docs/dalton/features/standalone-core.md` Phase ③），上述 16 项两种形态共用，显隐跟随 `channel_gateway` 及三个渠道子能力：核心安装配置 `CHANNEL_GATEWAY_URL`（或开启 `DALTON_CAP_CHANNEL_GATEWAY`）后，管理页显示渠道总开关与网关字段，子能力开启后再显示对应渠道的凭据与运行参数。微信官方固定协议地址 `DALTON_WEIXIN_API_BASE_URL`、`DALTON_WEIXIN_CDN_BASE_URL`（代码硬锁腾讯官方域名白名单且主接口附带 `Bearer <bot_token>`）共 **2 项**保留在网关环境。
2. **直接复用第 1–2 批底座**：沿用 `deployment_settings` 逐键加密表、`env > saved > unset` 来源优先级、`revision` 乐观锁、`dalton_deployment_settings_audit` 仅追加审计与 Redis `setup_settings:changed` 广播。`DALTON_DISCORD_BOT_TOKEN` 加入 `DEPLOYMENT_SECRET_ENV_NAMES`（`settings.py:1423` 已纳入 `SERVER_ONLY_CREDENTIAL_ENV_NAMES`）。`effective_capabilities()` 维持现有纯开关加父能力 `CHANNEL_GATEWAY` 求值（保持未配密钥时 `POST .../feishu-credentials` 返回 `503`、Discord 频道校验返回 `reason="no_token"`）；管理员在网页显式写 `DALTON_CAP_CHANNEL_FEISHU="true"` 或 `DALTON_CAP_CHANNEL_DISCORD="true"` 时，由 `store.write_settings()` 校验父能力及对应凭据已就绪。
3. **飞书 Vault 一次性幂等迁移（`d068`，接当前迁移链头 `d067`）与全消费者收口**：
   - 新增迁移 `src/dalton/migrations/versions/d068_feishu_vault_migration.py`（`revision = "d068"`, `down_revision = "d067"`），调用可重复执行的幂等函数 `migrate_feishu_vault_credentials(conn)`：在同一事务内获取 `pg_advisory_xact_lock(hashtext('dalton_deployment_settings'))` 并 `FOR UPDATE` 锁定 `dalton_deployment_settings_meta`；若 `deployment_settings` 已存在 `DALTON_FEISHU_APP_ID` 或 `DALTON_FEISHU_APP_SECRET` 任一行则直接跳过；若均为空，按旧路径主管理员规则读取主管理员在 `user_vault_secrets` 中的成对飞书凭据（单条 SQL 一次读出整对），若 Vault 已有完整成对凭据但缺少 `BYOK_ENCRYPTION_KEY` 或无法用它解密则显式报错失败（不记录 `d068` 已完成，待补齐密钥后重跑）；双键齐全合法时以 `BYOK_ENCRYPTION_KEY` 加密写入 `deployment_settings`（`ON CONFLICT DO NOTHING`）、递增 `revision + 1` 并追加两条 `action='set'` 审计记录（`actor_user_id='system:migration_d068'`）；空库、无凭据或只有半对时直接跳过，保留 `user_vault_secrets` 原行以支持无损回退，`downgrade()` 为空操作；`--sql` 离线模式不执行数据迁移（避免把密钥写进脚本），需在线升级。
   - 将唯一仍直读 Vault 的研报投递群成员校验 `src/dalton/services/report_delivery.py:642` 改为调用 `resolve_feishu_app_credentials()`（兼容端点 `data_task_notifications_router.py:103` 与个人连接模块已调用该接口）；随后将 `feishu_app` 的 `vault_fallback` 设为 `False`，移除 `store.py` 飞书只读锁及 `snapshot.py` / `router.py` / `probes.py` 的 Vault 回退分支。修改已存 `DALTON_FEISHU_APP_ID` 时由前端弹窗提示重启网关与成员重绑飞书账号（后端个人连接 `oauth_client_id` 与渠道身份 `feishu_app_id` 已自动识别应用变更）。
4. **渠道网关启动拉取与重启提示（双模式热重连留待排期）**：
   - 后端在 `src/dalton/app/channels_router.py` 新增 `POST /api/v1/dalton/channels/internal/runtime-credentials`（鉴权同旧端点：`require_capability_dep(CapabilityId.CHANNEL_GATEWAY)` + `require_channel_service_token`，拒绝查询参数与 `X-User-Id`，响应头 `Cache-Control: no-store`），从当前快照返回 `{revision, web_base_url, colleague_dispatch_enabled, status_feedback, feishu: {enabled, app_id, app_secret}, discord: {enabled, bot_token, application_id}, weixin: {enabled}}`（`web_base_url` 未配时取 `get_dalton_public_app_url()`，凭据未就绪时对应密钥字段返回空串）；保留旧兼容端点 `POST .../feishu-credentials` 供未升级的 `vault` 模式网关重启取钥。
   - 网关 `integrations/dalton-channel-gateway/src/config.ts` 将 `FeishuCredentialSource` 扩展为 `"vault" | "env" | "deployment"`（未显式设置时默认保持 `"env"`；宿主机模板 `com.dalton.channel-gateway.plist.template` 在步骤 3a 设为 `"deployment"` 并暂留现有 B5 开关与 `WEB_BASE_URL`，待步骤 3b 网页可写后再从模板移除）；`"deployment"` 模式下在 `loadSecureGatewayEnvFile` 拦截 `channel-gateway.env` 中的明文飞书与 Discord 密钥，由 `prepareGatewayRuntime()` 在构造适配器前拉取一次 `runtime-credentials` 并保留网关进程显式环境变量覆盖优先级（飞书与 Discord 凭据按整对覆盖，半对时回落拉取结果并仅按键名告警）；网页网关字段统一标记 `requires_restart="gateway_hint"`，保存后提示重启网关命令。

#### 5.3.2 两步独立实施与验收清单

1. **步骤 3a：飞书 Vault 迁移（`d068`）、后端凭据组与网关启动拉取（`DEFAULT_MAX_BATCH` 保持 `2`）**
   - **新增与修改文件**：
     - 迁移与后端消费方：新增 `src/dalton/migrations/versions/d068_feishu_vault_migration.py`（`down_revision = "d067"`）与迁移辅助函数；修改 `src/dalton/services/report_delivery.py:642` 改调 `resolve_feishu_app_credentials()`，修改 `src/dalton/app/router.py:3397` 与 `src/dalton/database/data_task_notifications.py:154` 改调 `get_credential_group("discord_bot")`。
     - 部署凭据模块（`src/dalton/deployment_credentials/`）：`catalog.py`（定义 `EVERFLOW_ONLY_PROFILES`、`BATCH3_FIELD_SPECS` 共 17 项 `batch=3`、`"discord_bot"` 组、`DEPLOYMENT_SECRET_ENV_NAMES` 加入 `DALTON_DISCORD_BOT_TOKEN`、`"feishu_app"` 设 `vault_fallback=False`；`DEFAULT_MAX_BATCH` 保持 `2`）、`snapshot.py`（移除飞书 Vault 预载与回退，导出网关运行期配置组装函数）、`store.py`（移除 `feishu_bot_readonly_in_batch1` 锁，新增 `discord_bot` 校验、超时与并发上限数值校验、`WEB_BASE_URL` 校验及 `DALTON_CAP_CHANNEL_FEISHU` / `DISCORD` 显式写 `"true"` 前置校验）、`probes.py`（新增 `discord_bot` 官方 `/api/v10/oauth2/applications/@me` 探测并移除飞书 Vault 分支）、`router.py`（移除 `vault_readonly` / `vault_error` 投影）。
     - 网关内部接口与网关进程：修改 `src/dalton/app/channels_router.py`（挂载 `POST /internal/runtime-credentials`）与 `src/dalton/app/data_task_notifications_router.py`（移除旧 Vault 异常分支，保持 `200/503` 响应契约）；修改 `integrations/dalton-channel-gateway/src/{config,vault-credentials,main}.ts`（支持 `"deployment"` 启动拉取、按整对进程环境覆盖与环境文件明文密钥拒启）及 `scripts/dalton/launchd/com.dalton.channel-gateway.plist.template`（`DALTON_FEISHU_CREDENTIAL_SOURCE=deployment`，本步保留原有 B5 开关与 `WEB_BASE_URL`）。
     - 静态对账单测与单元测试：修改 `tests/unit/dalton/test_deployment_credentials_env_inventory.py`——① 新增 `inv["B5"]` 解析，断言 `BATCH3_FIELD_SPECS`（17 项）加 2 项留归环境微信协议地址精确等于 `inv["B5"]`（19 项）；② 补充扫描 `integrations/dalton-channel-gateway/src/**/*.ts` 的 `env.<KEY>` 读取，同步将网关现有的 `DALTON_PENDING_FINALIZE_FLUSH_INTERVAL_MS`（`config.ts:226`）补入本文 §1.7.3 A6（计数更新为 §1.7.3 `44` 项、§1.7 `243` 项、全仓 `703` 项）；新增 `tests/unit/dalton/test_feishu_vault_migration.py`，更新 `tests/unit/dalton/test_deployment_credentials_api.py` 与 `integrations/dalton-channel-gateway/test/{config,vault-credentials,runtime-credentials}.test.ts`。
   - **验收方法**：
     - `bash scripts/dalton/check_hooks.sh --strict && uv run ruff check src/dalton/ tests/unit/dalton/`
     - `uv run pytest tests/unit/dalton/test_deployment_credentials_env_inventory.py tests/unit/dalton/test_feishu_vault_migration.py tests/unit/dalton/test_deployment_credentials_api.py tests/unit/server/services/setup_settings/test_setup_settings.py -v --tb=short`（覆盖 `d068` 空库跳过、重复执行幂等、迁后旧 `vault` 端点与 `report_delivery.py` 取钥、`discord_bot` 探测及 `DEFAULT_MAX_BATCH=2` 门禁）
     - `cd integrations/dalton-channel-gateway && pnpm test && pnpm build`（覆盖 `"env"` 默认兼容、`"vault"` 兼容、`"deployment"` 启动拉取与显式环境覆盖、明文密钥文件拒启）
2. **步骤 3b：管理页面开放（切换 `DEFAULT_MAX_BATCH=3`）、重启网关提示、研究总监注册表与文档门禁**
   - **修改文件**：
     - 开放批次与前端面板：修改 `src/dalton/deployment_credentials/catalog.py` 将 `DEFAULT_MAX_BATCH` 设为 `3`；网页可写后，从 `scripts/dalton/launchd/com.dalton.channel-gateway.plist.template` 移除 `DALTON_FEISHU_ENABLED`、`DALTON_DISCORD_ENABLED`、`DALTON_WEIXIN_ENABLED`、`WEB_BASE_URL`、`DALTON_COLLEAGUE_DISPATCH_ENABLED` 等 B5 开关与地址（由后端运行期拉取下发，并同步更新对应单测）；修改 `web/src/lib/dalton/deploymentCredentials.ts`、`web/src/pages/Settings/panels/dalton/DaltonDeploymentCredentialsPanel.tsx` 与 `web/src/locales/settings/{zh-CN,en-US}.json`（渲染 `channels` 分区卡片，移除飞书 `vault_readonly` / `vault_error` 只读徽标，增加修改已存 `DALTON_FEISHU_APP_ID` 的确认提示弹窗，以及保存 `gateway_hint` 字段后的重启网关命令提示条）。
     - 研究总监注册表与文档：修改 `src/dalton/settings_registry.yaml`（登记第 3 批网页开放项，`surface: /settings?tab=deploymentCredentials`、`cos: excluded:admin_session_only`、`profiles: [everflow]`）；在 `{/* DALTON_DOC:everflow */}` 条件块内更新 `docs-site/src/content/docs/get-started/admin-integrations.mdx` 与 `docs-site/src/content/docs/everflow/settings-guide.mdx`。
     - 测试同步：修改 `tests/unit/dalton/test_settings_registry.py`（纳入 `BATCH3_FIELD_SPECS` 对账）、`tests/unit/dalton/test_b3_part2_content_coverage_share_docs.py`（更新第 870 行原第 1 批飞书只读文案断言并刷新 `docs_site_everflow_sha256.json`）、`web/src/pages/Settings/panels/dalton/__tests__/DaltonDeploymentCredentialsPanel.test.tsx` 与 `web/src/locales/__tests__/keys.test.ts`。
   - **验收方法与回退**：
     - `cd web && pnpm typecheck && pnpm test src/pages/Settings/ src/locales/__tests__/keys.test.ts && VITE_HOST_MODE=platform VITE_SUPABASE_URL=https://example.supabase.co VITE_SUPABASE_PUBLISHABLE_KEY=sb_publishable_test pnpm build`
     - `uv run pytest tests/unit/dalton/test_settings_registry.py tests/unit/dalton/test_b3_part2_content_coverage_share_docs.py tests/unit/dalton/test_deployment_credentials_api.py -v --tb=short`
     - **回退方式与迁移注意**：将 `DEFAULT_MAX_BATCH` 切回 `2` 即可收起第 3 批卡片（已迁入 `deployment_settings` 的飞书凭据属第 1 批字段继续生效）。若需回退步骤 3a 代码，须先执行 `uv run alembic -c src/dalton/alembic.ini downgrade d067`（Dalton 迁移链，版本表 `alembic_version_dalton`） 将数据库版本退回 `d067`（`downgrade()` 为空操作、不删改数据，且 `user_vault_secrets` 原行完整保留），再部署旧代码，以避免旧代码因不认识 `d068` 版本号而启动失败；另需注意离线模式（`uv run alembic -c src/dalton/alembic.ini upgrade --sql`）不执行 `d068` 数据迁移（避免把密钥写进 SQL 脚本），必须执行在线升级。

### 第 4 批与声明式归属收口（可直接开发）：b/d 类归属底座、动态兜底模型、转写拉取、前端公开配置与 c 类插件声明（B6 38 项 + D2/D3 15 项）

#### 5.4.1 定稿范围与简化契约

1. **B6 声明式归属划分与底座复用（全量对账 38 项，零新增数据库迁移）**：
   - 直接复用第 1–3 批 `deployment_settings` 加密存储、`env > saved > unset` 来源优先级、`d063` 仅追加审计、`DaltonDeploymentCredentialsPanel.tsx` 与 Redis `setup_settings:changed` 广播（60 秒轮询兜底）；Dalton 迁移链维持当前头 `d069_channel_context_menu_drafts.py`。
   - 按 §2.1 归属机制组织 `section="llm_embedding_asr"`（双形态统一 `profiles=ALL_PROFILES`）：① **d 类模型厂商密钥**由 `iter_active_llm_field_specs()` 从合并模型目录动态推导（覆盖 `providers.json` 中全部 22 家按量 API / Coding Plan 厂商，当前默认目录激活 13 家；OpenAI / Anthropic、向量嵌入与 Whisper 自定义基础端点变量留归 A6 `.env`，探测只打目录官方地址或环境地址）；② **b 类对话语义归档**保留顶层三态开关 `DALTON_CAP_CONVERSATION_ARCHIVE` 常驻，8 项 `DALTON_EMBEDDING_*` / `DALTON_EMBED_MAX_CONCURRENCY` 绑定 `CapabilityOwner(CONVERSATION_ARCHIVE)`；③ **b 类语音转写**保留顶层总开关 `DALTON_CAP_TRANSCRIPTION` 常驻（写入 `"true"` 时校验转写存储与 `DALTON_TRANSCRIPTION_TOKEN` 已就绪），4 项 `DALTON_WHISPER_*` 绑定 `CapabilityOwner(TRANSCRIPTION)` 加 Whisper 工作器谓词（Everflow 生产固定走宿主机 `seed_asr`，自动隐藏 Whisper 参数）。
   - 保留 **2 项 `.env` 兼容别名**于 `env_lock_keys`：`GOOGLE_API_KEY`、`DALTON_TRANSCRIPTION_ENABLED`；将模型目录全部 22 家厂商密钥、`DALTON_EMBEDDING_API_KEY`、`DALTON_WHISPER_API_KEY` 及 `GOOGLE_API_KEY` 全量纳入 `DEPLOYMENT_SECRET_ENV_NAMES` 与 `SERVER_ONLY_CREDENTIAL_ENV_NAMES`（无论该厂商或能力当前是否启用），统一执行沙箱拒载与日志输出脱敏。
2. **默认与现金兜底模型按已配凭据动态选择（严守分离原则）**：
   - 在 `src/dalton/llm/role_policy.py` 新增 `resolve_first_available_api_model(*, user_id=None, require_tool_calling=True, allow_byok=True, allow_deployment=True) -> str`：按合并后的模型目录（`LLM.get_model_config()`，上游受保护文件保持原样）顺序遍历 `access_type == "api_key"` 且 `runs_manifest_models(provider)` 为真的按量 API 变体（过滤隐藏变体、`contributor` 受限变体、`disabled_providers` 及要求工具调用时的纯文本变体），核验当前就绪凭据（团队/个人 BYOK 或部署级 `deployment_key(provider)`）后返回首个可用模型标识。
   - **无人值守现金兜底**：将 `src/dalton/dalton.core.yaml:63`（及同步 `src/dalton/dalton.yaml:147`）的 `autonomy.unattended_cash_fallback_model` 置为空串 `""`，移除 `unattended_cash_fallback.py:76` 导入期常量冻结并将 `has_deepseek_cash_credentials` 收敛为通用 `has_cash_fallback_credentials`（原因码 `cash_credentials_missing`）；当未显式指定覆盖模型时自动调用 `resolve_first_available_api_model()`。
   - **核心版默认对话与辅助角色兜底**：将 `agent_config.core.yaml:8-10` 的 `llm.name` 与 `llm.background` 置为空串 `""`（Everflow 的 `*-oauth` 默认配置继续留在 `agent_config.dalton.yaml` 与 `CapabilityId.NATIVE_OAUTH_SYNC` 之后）；在 `src/server/services/llm/config.py:147,235` 通过 `DALTON-HOOK(deployment-credentials)` 使默认槽位为空时动态回落首个可用按量 API 模型，并在 `role_policy.py:749` 接入 `assist` / `audit` / `language` 末级部署兜底。
3. **语音转写服务启动拉取、自定义端点密钥隔离与存量磁盘任务只读查询（§7 复核项 4–6 落地）**：
   - **密钥去向隔离**：① 开启 `DALTON_WHISPER_ALLOW_NO_AUTH="true"` 时要求显式提供 `DALTON_WHISPER_API_BASE_URL`、置空 `api_key` 并省略 `Authorization` 请求头；② 仅当生效 `api_base_url` 主机为官方 `api.openai.com` 且关闭免鉴权时才回退读取 `OPENAI_API_KEY`，自定义鉴权端点要求专用 `DALTON_WHISPER_API_KEY`；③ 自定义端点在保存、探测与启动时统一经 `src/dalton/llm/egress_policy.py` 校验（`follow_redirects=False`）。
   - **启动拉取与磁盘任务只读查询**：后端新增 `POST /api/v1/dalton/transcriptions/internal/runtime-credentials`（`DALTON_TRANSCRIPTION_TOKEN` 常量时间校验，`Cache-Control: no-store`）；`docker-compose.core.yml:261` 为 `transcription` 注入 `DALTON_BACKEND_URL: http://backend:8000`，容器启动时拉取一次填充未显式注入项（容器 `.env` 优先）；网页保存后运行中容器继续跑完在途任务，页面展示 `transcription_hint` 提示排空或重启；`transcription_service/app.py:291,446` 在存储与音视频工具就绪而仅缺转写密钥时以 `UnconfiguredAsrWorker` 持锁启动 `AsrJobManager`，仅在 `intake=True`（提交/重试）返回 `503 service_misconfigured`，保留存量磁盘任务 `GET` 状态/结果只读查询与取消（运行期轮询热轮换归入 §9）。
4. **前端运行期公开配置（`GET /api/v1/dalton/public-config`）与遗留变量清理**：
   - 后端在 `src/dalton/app/router.py` 挂载免登录 `GET /api/v1/dalton/public-config`（`Cache-Control: no-store`），基于 `src.dalton.profile` 与生效配置返回 `{profile, auth_mode, brand_name, brand_mark, invite_email_domain, supabase_url, supabase_publishable_key, auth_user_id, cookie_domain, contact_emails, privacy_url}`（按当前 `auth_mode` 按需返回对应认证参数，`VITE_SUPPORT_CONTACT_ENABLED` 确认为上游 `platform` 空操作保持归档）；`BRAND_NAME` 的 `requires_restart` 更新为 `"none"`。
   - 前端在 `web/src/main.tsx:51` 首屏渲染前并发执行 `loadDaltonPublicConfig()`（超时 `3s`，网络异常回退构建期 `import.meta.env.VITE_*`），驱动认证、品牌、Cookie 作用域与支持/隐私链接，登录后随 `useCapabilities()` 同步更新 SPA 标题与 `{brand}` 插值（静态 `/help` 保持构建期中性标题，归入 §9）；将 3 处遗留 `VITE_DALTON_MODE` 统一替换为 `isDaltonBuild`（`brand.ts:41`）。

#### 5.4.2 七步独立实施与验收清单（每步 ≤ 10 个文件、约 1 小时开发量；先做 b、d 类，c 类后置）

1. **步骤 4c'（第一步优先落地）：b 类能力归属过滤 + d 类模型厂商动态推导（改造 lane 163 在途 4c，9 个文件，保持 `DEFAULT_MAX_BATCH = 3`）**
   - **修改文件**：`src/dalton/deployment_credentials/catalog.py`、`src/dalton/deployment_credentials/snapshot.py`、`src/dalton/deployment_credentials/store.py`、`src/dalton/deployment_credentials/probes.py`、`src/dalton/deployment_credentials/router.py`、`src/dalton/settings_registry.yaml`、`tests/unit/dalton/test_deployment_credentials_api.py`、`tests/unit/dalton/test_deployment_credentials_env_inventory.py`、`tests/unit/dalton/test_settings_registry.py`。
   - **实施要点**：新增 `owner: CredentialOwner` 与统一 `is_field_owner_enabled(owner, env_view)`，替换第 3–4 批 `EVERFLOW_ONLY_PROFILES` / `CORE_ONLY_PROFILES` 硬编码并为 B1/B4/B5/B6 共 37 项从属字段绑定 `CapabilityOwner`；删去 `BATCH4_FIELD_SPECS` 中 22 项手工 LLM 字段与静态 `*_llm` 组，实现 `iter_active_llm_field_specs()` 从 `LLM.get_model_config()` 动态生成启用厂商字段与探测；`GET`、`PUT`（按合并草稿状态校验，归属关闭返回 `422 owner_disabled`）、`/test` 与 `effective_values(rows)` 接入归属过滤，沙箱脱敏保持全量密钥。
   - **验收方法**：`uv run pytest tests/unit/dalton/test_deployment_credentials_api.py tests/unit/dalton/test_deployment_credentials_env_inventory.py tests/unit/dalton/test_settings_registry.py tests/unit/server/services/setup_settings/test_setup_settings.py -v --tb=short`（验证能力关闭时从属字段自动隐去且已存密文保留、模型目录启用新厂商后字段自动出现、双形态同一套逻辑通过）。
2. **步骤 4a：默认与无人值守兜底模型改为按已配凭据动态选择（7 个文件，独立可上线）**
   - **修改文件**：`src/dalton/llm/role_policy.py`、`src/dalton/llm/unattended_cash_fallback.py`、`src/server/services/llm/config.py`、`agent_config.core.yaml`、`src/dalton/dalton.core.yaml`、`src/dalton/dalton.yaml`、`tests/unit/dalton/test_dynamic_api_model_fallback.py`。
   - **实施要点**：实现 `resolve_first_available_api_model()`；清空 YAML 中写死的兜底模型名与 `agent_config.core.yaml` 默认模型名；通过 `DALTON-HOOK(deployment-credentials)` 接入默认路由、无人值守现金保底与辅助角色末级回退。
   - **验收方法**：`uv run pytest tests/unit/dalton/test_dynamic_api_model_fallback.py tests/unit/dalton/test_unattended_cash_fallback.py tests/unit/server/services/llm/ -v --tb=short`。
3. **步骤 4b：转写服务启动拉取、自定义端点密钥隔离与环境变量对账（8 个文件，独立可上线）**
   - **修改文件**：`src/dalton/transcription_service/whisper_worker.py`、`src/dalton/transcription_service/worker_registry.py`、`src/dalton/transcription_service/app.py`、`src/dalton/app/transcriptions.py`、`docker-compose.core.yml`、`docs/dalton/features/deployment-credentials.md`、`tests/unit/dalton/test_deployment_credentials_env_inventory.py`、`tests/unit/dalton/test_transcription_service_startup.py`。
   - **实施要点**：收紧 `OPENAI_API_KEY` 仅对 `api.openai.com` 回退、免鉴权请求省略认证头；新增内部拉取端点与容器启动拉取；仅缺 ASR 密钥时放行磁盘存量任务 `GET` 查询；将工作器 3 项超时/上传上限参数正式迁入本文 §1.7.3 A6（`ZAI_API_BASE` 记入 §1.6），同步更新静态对账单测计数断言并开启 `_scan_python_src_env_keys(track_aliases=True)`。
   - **验收方法**：`uv run pytest tests/unit/dalton/test_transcription_service_startup.py tests/unit/dalton/test_deployment_credentials_env_inventory.py tests/unit/dalton/transcription_service/ -v --tb=short`。
4. **步骤 4d：管理页面接入开关联动展开并开放第 4 批（切换 `DEFAULT_MAX_BATCH = 4`，8 个文件）**
   - **修改文件**：`src/dalton/deployment_credentials/catalog.py`、`web/src/lib/dalton/deploymentCredentials.ts`、`web/src/pages/Settings/panels/dalton/DaltonDeploymentCredentialsPanel.tsx`、`web/src/locales/settings/zh-CN.json`、`web/src/locales/settings/en-US.json`、`docs-site/src/content/docs/get-started/admin-integrations.mdx`、`docs/dalton/dev-guide/STANDALONE-DEPLOY.md`、`web/src/pages/Settings/panels/dalton/__tests__/DaltonDeploymentCredentialsPanel.test.tsx`。
   - **实施要点**：切换 `DEFAULT_MAX_BATCH = 4`；前端按后端返回的动态字段与草稿 `DALTON_CAP_*` 开关状态即时展开/折叠从属凭据区，渲染 `llm_embedding_asr` 三子区卡片、向量维度提示与 `transcription_hint` 重启横幅；更新帮助站与部署指南。
   - **验收方法**：`cd web && pnpm typecheck && pnpm test src/pages/Settings/ src/locales/__tests__/keys.test.ts` 及 `uv run pytest tests/unit/dalton/test_b3_part2_content_coverage_share_docs.py -v --tb=short`。
5. **步骤 4e：后端 `public-config` 端点与前端认证/品牌首屏运行期加载（9 个文件）**
   - **修改文件**：`src/dalton/app/router.py`、`src/dalton/deployment_credentials/catalog.py`、`web/src/config/publicConfig.ts`、`web/src/main.tsx`、`web/src/config/brand.ts`、`web/src/config/daltonAuth.ts`、`web/src/lib/supabase.ts`、`web/src/config/localUser.ts`、`tests/unit/dalton/test_public_config.py`。
   - **实施要点**：挂载免登录 `GET /api/v1/dalton/public-config` 并将 `BRAND_NAME` 切为 `requires_restart="none"`；`main.tsx` 渲染前加载公开配置并驱动 `auth_mode`、`profile`、`brand_name`、`brand_mark`、`invite_email_domain` 与 Supabase / 免密身份初始化，登录后与 `useCapabilities().brandName` 联动刷新标题与 `{brand}` 插值。
   - **验收方法**：`uv run pytest tests/unit/dalton/test_public_config.py -v --tb=short` 与 `cd web && pnpm typecheck && pnpm test src/config/`。
6. **步骤 4f：外围公开链接/Cookie 透传与 `VITE_DALTON_MODE` 退役清理（7 个文件）**
   - **修改文件**：`web/src/lib/locale.ts`、`web/src/config/supportLinks.ts`、`web/src/pages/Settings/panels/dalton/PersonalIntegrationsCard.tsx`、`web/src/components/Main/Main.tsx`、`web/src/components/nav/useNavItems.ts`、`web/src/pages/ChatAgent/session/interrupts/creditPauseCard.ts`、`web/src/config/__tests__/publicConfig.test.ts`。
   - **实施要点**：将 `cookie_domain`、`contact_emails`、`privacy_url` 接入 `publicConfig` 读取（保留构建期回退）；将 `Main.tsx`、`useNavItems.ts`、`creditPauseCard.ts` 中 3 处 `VITE_DALTON_MODE` 替换为 `isDaltonBuild`。
   - **验收方法**：`cd web && pnpm typecheck && pnpm test && pnpm build`（同时检验首屏关键包体积保持在 `490 KiB` 预算内）。
7. **步骤 4g（后置收口）：c 类插件 `deployment_blueprints` 与网页搜索清单迁移（9 个文件，独立可上线）**
   - **修改文件**：`src/ptc_agent/config/core.py`、`src/ptc_agent/config/plugins.py`、`plugins/dalton_sec/plugin.json`、`plugins/langalpha_market_data/plugin.json`、`plugins/firecrawl/plugin.json`、`scripts/dalton/check_hooks.sh`、`src/dalton/deployment_credentials/catalog.py`、`tests/unit/dalton/test_deployment_credentials_api.py`、`tests/unit/dalton/test_settings_registry.py`。
   - **实施要点**：在 `core.py` 与 `plugins.py`（标注 `DALTON-HOOK(deployment-credentials)`）解析 `deployment_blueprints: list[VaultBlueprint]`（将无注释 JSON `plugins/langalpha_market_data/plugin.json` 登记入 `check_hooks.sh` 的 `AUDIT_EXEMPT_FILES`）；`SEC_USER_AGENT`、`FMP_API_KEY` 迁入插件清单声明，5 家搜索引擎与 `FIRECRAWL_API_KEY` 密钥池改为从 `src/tools/web/manifest.py:get_web_providers()` 动态汇总并叠加池化与探测配置，仅在对应插件或搜索/抓取服务商启用时显示。
   - **验收方法**：`bash scripts/dalton/check_hooks.sh --strict && uv run pytest tests/unit/dalton/test_deployment_credentials_api.py tests/unit/dalton/test_settings_registry.py tests/unit/dalton/test_deployment_credentials_env_inventory.py -v --tb=short`（验证禁用插件或搜索服务商后对应密钥行自动隐藏，已存 `FMP_API_KEY` 与 `firecrawl_keys` 读写探测契约保持一致）。
   - **已知边界**：
     - `web_providers.json` 随代码发布，应用启动时读取；文件内容由测试保证。
     - 通过插件 `deployment_blueprints` 新增、且没有静态凭据组的密钥，读取随插件在场；现有 FMP、SEC、Firecrawl 均有静态组。

---

## 6. 第 1 批已确认架构决策归档（Lead 拍板定稿）

本轮正式划清两份设计边界并拍板定稿 **第 1 批部署级凭据（Google OAuth 客户端凭据、飞书应用凭据与飞书事件验签双键）** 的架构契约；第 2–4 批的专项设计问题归入 §7 在各批开工前复核定稿：

| 编号 | 决策主题 | 第 1 批正式定稿方案 |
|---|---|---|
| **1** | **B1 凭据范围、动态回调地址读取与 Google 真实探测** | 第 1 批当时 B1 网页白名单先收纳 `DALTON_GOOGLE_OAUTH_CLIENT_ID / SECRET`、`DALTON_FEISHU_APP_ID / SECRET` 及飞书事件订阅验签 `DALTON_FEISHU_ENCRYPT_KEY / VERIFICATION_TOKEN` 共 6 项凭据（后续按 §1.3 B1 补齐 4 项个人连接器能力开关，B1 现共 10 项）；管理页展示与探测使用的回调地址统一由 `PUBLIC_APP_URL` 拼接个人连接设计导出的路由代码常量生成；校验 Google 回调地址满足公网后缀 `https://` 或回环地址前置条件；连通性探测直接调用 Google 官方令牌端点核验客户端密钥有效。 |
| **2** | **唯一读取接口契约、严格 Vault 错误归类与网关换钥实时生效** | 沿用逐键密文表 `deployment_settings`，在迁移 `d0XX_deployment_settings_audit.py` 建立 `dalton_deployment_settings_meta`、带语句级 `BEFORE UPDATE OR DELETE OR TRUNCATE` 触发器的 `dalton_deployment_settings_audit` 及 `dalton_sandbox_feishu_vault_scrub`。由本文 §2.3 唯一定义 `get_credential_group()` / `resolve_credential_group()`（返回 `CredentialGroupResult`，覆盖 `"google_oauth"`、`"feishu_app"`、`"feishu_event"` 三组与 6 个唯一环境变量键名），按 **`env > saved（同一 REPEATABLE READ 修订号）> vault_readonly / vault_error > unset`** 选定唯一来源，个人连接、兼容端点与渠道网关等所有消费者统一通过这组接口读取；严格主管理员查询将数据库异常归为独立 `vault_error` 状态保持写锁；当 `"feishu_app"` 生效来源为 Vault 时兼容端点 `POST .../feishu-credentials` 每次请求实时读取主管理员 Vault 并更新本进程槽位，配合 Vault 更新提交后触发设置快照刷新，确保按现网规程「Vault 换钥后立即重启网关」拿到最新密钥（`200` 包络、鉴权与错误码原样保持）。 |
| **3** | **管理员会话鉴权、沙箱三层隔离、存量沙箱在线清理与免密引导页** | `/api/v1/dalton/deployment-settings*` 仅放行 `local` 或 `supabase` 可验证登录会话管理员，对 `X-Service-Token` 与 `DALTON_AUTH_MODE=oss` 免密身份返回 `403 Forbidden`，免密模式前端展示静态提示页；服务端密钥与专用飞书凭据通过环境变量双检黑名单、高熵值擦除、沙箱 Vault 文件同步前置剔除（`computer_manager/_mcp.py` 与 `sandbox/assets.py`）及第 1 批 `SandboxFeishuVaultScrubber` + 启动钩子一次性在线清理（上线后主动删除已运行与下次启动沙箱磁盘 Vault 文件中的旧飞书凭据，失败重试并记录于 `dalton_sandbox_feishu_vault_scrub`）实现隔离，后端与网关受控读取维持原状。 |
| **4** | **三态布尔开关、飞书只读保护与两份设计边界划分** | 通用布尔开关采用三态（开启写 `"true"`、关闭写显式 `"false"`、恢复默认执行 `DELETE` 删行），个人连接器能力开关名、默认值与交付批次统一引用个人连接设计；第 1 批对 `user_vault_secrets` 纯只读，`vault_readonly` / `vault_error` 锁定 `"feishu_app"` 双键写入而 `"feishu_event"` 验签双键保持独立可写；成员 OAuth 回调、`state` 核销、会话检查、回调日志脱敏与个人令牌归口个人连接设计（见 §6.1）。 |
| **5** | **内部网关连接地址归属与上游薄钩子边界** | 携带 `INTERNAL_SERVICE_TOKEN` 的 `CHANNEL_GATEWAY_URL` 及网关启动参数留在服务器/网关环境（A6）；上游 `setup_settings` 保留 3 处薄钩子并与沙箱/Vault 同步钩子共用 `DALTON-HOOK(deployment-credentials)`，维持 Dalton 沙箱 `autodetect=False`。 |

### 6.1 移交个人连接设计（`docs/dalton/features/google-workspace-official.md`）

按本轮职责边界划分，以下属于成员个人连接授权流程与能力定义的事项统一移交 `docs/dalton/features/google-workspace-official.md` 负责规定与验收：

1. **OAuth 回调路由常量导出、部署凭据读取契约引用与联调对齐**（Codex A1、r6 高-1）：在个人连接设计中权威定义并导出 Google 与飞书 OAuth 回调路由代码常量，供「集成凭据」管理页展示与客户端探测直接引用；将个人连接设计中的部署级凭据环境变量键名与来源优先级统一改为引用本文 §2.3 的 `get_credential_group()` / `resolve_credential_group()` 契约，并用管理页展示的回调地址完成端到端联调。
2. **个人连接器能力开关名、各部署形态默认值、成员设置入口与交付批次**（Codex A1）：在个人连接设计中统一定义各个人连接器能力键名（`CapabilityId` / `DALTON_CAP_*`）、独立核心版与 Everflow 默认开闭值、`connector_providers` 指纹、成员「设置 → 外部集成」导航门禁与卡片拆分、以及日历/邮箱各连接器的交付批次，供「集成凭据」面板按常量挂载三态开关。
3. **服务端一次性 `state` 状态表与按认证模式（`local` / `supabase`）检查原会话**（Codex A2、Grok r5 高）：统一定义服务端 `state` 表结构与免浏览器 `Bearer` 原子核销接口（由服务端状态取出 `user_id`、`oauth_client_id` 与会话上下文，10 分钟过期、用后作废），并按 `DALTON_AUTH_MODE` 分别规定换票前会话检查——`local` 模式保存访问 JWT 的 `sid` 并调用 `verify_local_session_active(user_id, session_id)` 核验本地会话有效；`supabase` 模式保存 `user_id` 与准入邮箱并在换票前复核用户仍在准入名单内（跳过查询 `dalton_local_sessions`），补充 `supabase` 成员换票验收。
4. **OAuth 回调查询串在 Caddy、Uvicorn 与请求追踪中的全链路脱敏**（Codex A3、Grok r5 B1）：在 `deploy/standalone/Caddyfile`、`deploy/dalton/Caddyfile`、后端 Uvicorn 访问日志过滤器 `SensitiveQueryLogFilter`（`src/dalton/auth/dispatch.py`）及请求追踪查询串过滤规则（`src/observability/private_query.py`）中统一抹除 OAuth 回调查询参数 `code` 与 `state`，验收成功与失败回调日志。
5. **个人连接令牌存储、账号稳定标识、`oauth_client_id` 变更重授权与跨进程串行刷新**（Codex r4 高-3 / 中-1、Grok r5 B4）：在个人连接设计对应章节（如 §4.2）完整落地个人令牌加密存储、Google 账号稳定标识核验、按实际授予权限范围（Scopes）启用功能、`oauth_client_id` 变更重授权标记、飞书 `offline_access`（离线访问权限范围）申请与跨 Worker（后端工作进程）串行刷新，并核对跨文档交叉引用章节号一致。

---

## 7. 第 2–4 批开工前复核清单

第 1 批（迁移 `d063`）、第 2 批与第 3 批（迁移 `d068`，当前迁移链头 `d069`）已全部上线；**本轮对照当前代码完成第 4 批开工前复核（编号 4–6）并定稿简化方案**，全表复核结论归档如下：

| 目标批次 | 复核编号与主题 | 原样记录的待解决问题与涉及代码位置 | 开工前复核状态与定稿结论 |
|---|---|---|---|
| **第 2 批** | **1. 存量 Docker 沙箱凭据刷新与内置 MCP 子进程环境同步**（Codex A） | 独立核心版 Docker 沙箱执行普通停止再启动时复用原容器及容器创建时的初始环境（`src/ptc_agent/core/sandbox/providers/docker.py:193`），沙箱内置 MCP（模型上下文协议）子进程同样沿用该环境（`src/ptc_agent/core/sandbox/mcp_client_runtime.py:379`）。仅按提示重启工作区后，`SEC_USER_AGENT` 与 `FMP_API_KEY` 可能仍保持旧值。 | **[已复核定稿 · r12]** 第 2 批定稿为「后端进程内立即生效 + 沙箱维持现状创建/重连注入 + 页面明确说明新建或重新创建电脑生效」：① 后端进程保存后立即重建 `FMPClient`（按密钥指纹 `key_fp = SHA-256(api_key)[:12]` 隔离内存缓存、行情路由 `quota_marker_reset()` 与 Redis 每日配额标记 `fmp:quota_exhausted:{key_fp}`，退役时清空缓存并收敛在途与新请求），并在展开 MCP 配置前同步刷新后端与数据任务容器（`task_config.py`）的 `SEC_USER_AGENT` 与 `EDGAR_IDENTITY`；② 沙箱侧维持现状机制（`FMP_API_KEY` 保持在 `DEPLOYMENT_SECRET_ENV_NAMES` 与 `SERVER_ONLY_CREDENTIAL_ENV_NAMES` 之外，沙箱可见性与按值过滤同 `.env` 完全一致；`plugins/dalton_sec/mcp.json` 同时传递 `SEC_USER_AGENT` 与 `EDGAR_IDENTITY`），新建计算机与通过「更改规格」重新创建的 Docker / Daytona / E2B 电脑在创建阶段注入最新值，本机 `local` 与受信任 SSH 在下一次重连或启动时经 `converge_env()` 更新 `env.{json,sh}` 并按需重启 `supervisor`，声明 `sandbox.platform_secrets` 的云部署沿用运维配置与后端启动对账流程；③ 换钥后存量托管沙箱继续持有旧值属已知现状，管理页面明确说明「新建或重新创建的工作区电脑使用新密钥」并提供唤起 `openComputersPanel({ view: 'list' })` 的「管理计算机」入口（执行新建计算机或「更改规格」重新创建电脑）；FMP 受限代理、运行中沙箱热下发与内置 MCP 子进程热轮换归档至 §9「后续可选增强」附录（详见 §2.2、§2.4.1、§2.4.2、§9）。 |
| **第 2 批** | **2. 动态编号搜索抓取密钥族与脚本变量归档统计**（Codex B / Grok B） | `src/dalton/web/firecrawl_dalton.py` 的 `load_firecrawl_api_keys` 动态读取的 `FIRECRAWL_API_KEY_2…N` 多密钥轮询变量族，以及 `scripts/standalone/upgrade.sh:1125`（`DALTON_MIGRATE_DRAIN_TIMEOUT_S`）、`scripts/dalton/ops/`（`DALTON_GATEWAY_WAIT_TIMEOUT`、`DALTON_PG_BACKUP_DIR`）尚未作为独立表项列入 §1 正文并重算统计。 | **[已复核定稿 · r12]** `FIRECRAWL_API_KEY` 与 `FIRECRAWL_API_KEY_2…N` 定稿为单一来源有序密钥池（`credential_group="firecrawl_keys"`）：统一按去空白后的非空环境值判定整池只读锁定（忽略 `.env` 空占位值），由 `key_pools` 独占网页写入（普通 `PUT.values` 传入主槽或编号槽时返回 `422 use_key_pools_field`），网页写入上限 16 槽，旧 `.env` 环境完整保留 `> 16` 连续槽位供 `firecrawl.py` 运行、管理页只读展示与探测共用；`PUT` 持锁核验 `expected_revision` 后紧凑重编号并删除 `> m` 尾部行，`/test` 探测已存槽位同样核验 `expected_revision` 防并发重排错位（`FIRECRAWL_BASE_URL` 留归 `.env`）；同时在 §1.7 完成独立核心脚本变量（29 项归 A6）、运维脚本变量（170 项归 C3）及 `src/`、网关与插件增量变量（44 项）共 243 项归档，全仓统计为 **704 项**（详见 §1.1、§1.7、§2.2、§2.3）。 |
| **第 3 批** | **3. Everflow 飞书迁移后旧模式网关与研报投递消费者切换**（Codex A） | 第 3 批开放网页更换飞书密钥后，若现网渠道网关仍以 `vault` 模式启动并调用旧内部端点（`integrations/dalton-channel-gateway/src/main.ts:174`），且研报投递群成员校验仍直接读取主管理员 Vault（`src/dalton/services/report_delivery.py:620`），按现有改造清单上线后网关与研报校验可能继续使用旧密钥。 | **[已复核定稿]** 对照当前代码核查：① 旧内部兼容端点 `src/dalton/app/data_task_notifications_router.py:103` 及个人连接/邮件/事件验签模块均已调用 `resolve_feishu_app_credentials()`（优先读 `env > saved`）；② 唯一仍直读 Vault 的代码为 `src/dalton/services/report_delivery.py:642`（原记录 `:620` 行号已漂移）；③ 网关 `main.ts:174` 与 `server.ts:286` 仅在启动时构造一次适配器（`outgoing` 模式无轮询循环）。因此第 3 批定稿为：新增幂等迁移 `d068`（接 `d067`）将主管理员 Vault 飞书凭据写入 `deployment_settings` 并保留原 Vault 行，将 `report_delivery.py:642` 切换至 `resolve_feishu_app_credentials()`，保留旧兼容端点供未升级 `vault` 模式网关重启取钥，新增 `POST /api/v1/dalton/channels/internal/runtime-credentials` 供 `"deployment"` 模式网关启动拉取，网页保存后提示重启网关；双模式运行期热重连移入 §9 留待排期（详见 §2.4 ④、§5.3）。 |
| **第 4 批** | **4. 语音转写自定义端点回退密钥去向隔离**（Codex A） | 转写配置填入自定义 `DALTON_WHISPER_API_BASE_URL` 且未填专用 `DALTON_WHISPER_API_KEY` 时，现有工作器会将全局 `OPENAI_API_KEY` 作为 Bearer 认证头发送给该自定义地址（`src/dalton/transcription_service/whisper_worker.py:90`、`278`）；即便开启 `DALTON_WHISPER_ALLOW_NO_AUTH` 免鉴权开关，存在回退密钥时仍会附带发送，仅靠 `/test` 探测无法约束实际转写请求。 | **[已复核定稿]** 对照当前代码核查：`whisper_worker.py:90-96` 无条件执行 `DALTON_WHISPER_API_KEY or OPENAI_API_KEY`，`:278-281` 在 `api_key` 非空时始终附带 `Authorization: Bearer`，`worker_registry.py:276-292` 也将 `OPENAI_API_KEY` 视为任意自定义地址有效密钥；同时 Everflow 生产宿主机守护进程 `com.dalton.transcription.plist.template:14-28` 固定走 `seed_asr`（C2）。定稿方案（落入 §1.3 B6、§2.3、§5.4.1 ③ 与步骤 4b）：5 项 `DALTON_WHISPER_*` 限定 `profiles={CORE}`；在 `store.py`、`worker_registry.py:276` 与 `whisper_worker.py:90,278` 三处统一约束——开启 `ALLOW_NO_AUTH` 时要求显式填 `API_BASE_URL`、置空 `api_key` 并省略 `Authorization` 头；仅当生效 `api_base_url` 主机为官方 `api.openai.com` 且关闭免鉴权时才允许回退 `OPENAI_API_KEY`；自定义地址统一经 `src/dalton/llm/egress_policy.py:65` 出站校验。 |
| **第 4 批** | **5. 语音转写清钥后的在途任务查询与 `.owner.lock` 持锁复用**（Codex A） | 清空转写密钥后若仅设置 `_misconfigured=True`，现有请求守卫（`src/dalton/transcription_service/app.py:430`）会让在途任务状态查询与结果获取一并返回 `503`；同时旧 `AsrJobManager` 仍持有 `.owner.lock` 单实例锁（`src/dalton/transcription_service/owner_lock.py:155`），补填密钥时若走未就绪分支新建 `AsrJobManager` 会争用同一把锁。 | **[已复核定稿]** 对照当前代码核查：`transcription_service/app.py:273-348` 仅在启动期 `_lifespan`（`:402`）构造一次 `AsrJobManager` 并获取 `.owner.lock`（`owner_lock.py:155`），请求守卫 `_require_manager` 已飘移至 `app.py:435-479` 并原生区分 `intake=True`（提交/重试）与只读查询，而当前服务尚无拉取 `deployment_settings` 的代码；`catalog.py:37` 已预置 `transcription_hint`。定稿简化方案（落入 §2.4 ④、§5.4.1 ③ 与步骤 4b）：复用第 3 批渠道网关的「容器启动经 `POST /api/v1/dalton/transcriptions/internal/runtime-credentials` 拉取一次 + 网页保存提示 `transcription_hint` 重启容器」模式（网页改配置时运行中容器保持原快照跑完在途任务，消除运行期锁争用）；同时在 `app.py:291,446` 中，当对象存储与 `ffmpeg`/`ffprobe` 就绪而仅缺 Whisper 密钥时，使用既有 `UnconfiguredAsrWorker`（`worker_registry.py:42`）正常持锁启动 `AsrJobManager`，仅拦截 `intake=True` 新任务提交并放行磁盘存量任务的只读 `GET` 查询与取消；运行期轮询热轮换归入 §9 留待排期。 |
| **第 4 批** | **6. 语音转写工作器超时等扩展运行期参数清单补齐**（Codex B） | `src/dalton/transcription_service/whisper_worker.py:124` 读取的 `DALTON_WHISPER_TIMEOUT_S` 等转写运行期参数尚未列入 §1 分类子表。 | **[已复核定稿]** 对照当前代码全量扫描（补齐 `test_deployment_credentials_env_inventory.py:286` 因 `track_aliases=False` 漏扫的别名读取）：`whisper_worker.py:124-128` 实际读取 `DALTON_WHISPER_TIMEOUT_S`、`DALTON_WHISPER_JOB_DEADLINE_S`、`DALTON_WHISPER_MAX_UPLOAD_BYTES` 共 3 项工作器调优参数（均属容器环境参数，归入 A6），另有第三方适配层 `src/llms/vendor/langchain_zai/chat_models.py:265` 的 SDK 回退键 `ZAI_API_BASE`（归入 §1.6）。定稿落入步骤 4b：将上述 3 项正式迁入 §1.7.3 A6（`ZAI_API_BASE` 记入 §1.6），同步开启单测 `_scan_python_src_env_keys(track_aliases=True)` 并更新 §1.7 计数断言（步骤 4b 落地时为 57 / 259 / 718，B1 补齐 4 项个人连接器开关后当前口径为 57 / 259 / 722）。 |

### B 类保留与核验事项（表后归档）

- **后端凭据热更新与渠道网关启动拉取边界**（Codex B）：后端工作进程对网页保存项经 Redis 通知热更新（漏通知时按 `follow.py` 60 秒轮询收敛）；`dalton-channel-gateway` 在进程启动时调用内部端点拉取最新凭据与运行期开关，网页保存网关项后提示管理员重启网关生效（双模式运行期热重连列入 §9 留待排期），已在 B1、B5 与 §2.4 ④ 统一写明。
- **§2.4 ①–③ 分批实施边界**（Grok B）：§2.4 ①–③ 的 SEC 重建前派生同步与双变量注入、APNs 退役排空、插件市场纯净 HTTPS 校验与同修订绑定、后端 FMP 客户端缓存与行情路由配额按密钥指纹隔离，以及沙箱维持现状机制与页面「管理计算机」重建入口方案已在第 2 批（r12）完成最终定稿，归属 §5.2.4 步骤 2a–2b 实施；FMP 受限代理与运行中沙箱热下发归入 §9 后续可选增强附录。
- **启用 `loads_saved_settings()` 存量行核查**（Grok B）：第 1 批上线前对生产数据库 `deployment_settings` 执行只读核查（空表行为保持一致），并由单测覆盖存量合法行导出与未注册键隔离。
- **Google 与飞书探测真实端点核对及令牌丢弃**（Codex B / Grok B）：第 1 批开发时对线上真实令牌端点核对 Google `invalid_grant` / `invalid_client` 与飞书 `0` / `10003`（参数错误）/ `10014`（应用状态不可用）及错误密钥响应并固化测试夹具；飞书探测成功（`code == 0`）时立即丢弃响应体中的真实 `tenant_access_token`，零缓存、零入日志。

---

## 8. 一致性自查

1. **定稿状态、全仓分类统计与全 4 批范围一致**：文首状态已更新为 **第 4 批最终定稿（全 4 批定稿完成 · 第 1–3 批已上线 · 第 4 批可直接开发）**；§1.2–§1.5 基线 463 项配置变量（A 类 225 + B 类 117 + C 类 94 + D 类 27）与 §1.7 脚本覆写及增量账本 259 项（§1.7.2 202 项 + §1.7.3 57 项；A 类 +65、C 类 +194）严格互斥，全仓累计归档 **722 项**与 §1.1 汇总表及静态单测一致；第 1 批（`d063`）、第 2 批与第 3 批（`d068`，当前链头 `d069`）已上线，第 4 批对 B6（38 项）定稿开放 36 项、合并别名 2 项，零新增数据库迁移，§7 复核项 1–6 已全部闭环。
2. **对外读取唯一契约与三态来源一致**：§2.3 唯一定义 `get_credential_group()` / `resolve_credential_group()`（返回 `CredentialGroupResult(group, source, revision, ready, values)`）及唯一环境变量键名清单，现行规则以 §2.3 为准：每组按 `env > saved > unset` 选定唯一来源（§6 为第 1 批历史记录，其中的来源描述反映当时状态）；个人连接、内部兼容端点、渠道网关及第 2 批后端行情消费者、插件市场（`MarketplaceCredentialSnapshot` 全链路同修订传递，纯净 HTTPS 无查询参数无片段校验且日志仅记主机名）与移动推送组全部经该契约读取凭据；`"feishu_event"` 组与 `"feishu_app"` 组各自择源、各自在网页编辑。
3. **兼容端点包络与网关换钥一致**：`POST /api/v1/dalton/channels/internal/data-task-notifications/feishu-credentials` 调用 `resolve_credential_group("feishu_app")`，按 `env > saved` 返回飞书应用凭据；管理员在部署设置页换钥后重启渠道网关即拿到新密钥。凭据就绪时返回 HTTP `200` + `{"credentials": {"DALTON_FEISHU_APP_ID", "DALTON_FEISHU_APP_SECRET"}}` 包络；环境与数据库两种来源都缺时返回 `503`（`vault_credentials_missing`，`missing` 列出两个键名），来源只配了半套时返回 `503` 及对应的缺失说明；`require_channel_service_token` 鉴权、`CHANNEL_GATEWAY` / `CHANNEL_FEISHU` 依赖与其余错误码原样保持。
4. **纯服务端凭据脱敏集合与 `FMP_API_KEY` 沙箱现状边界一致**：`DEPLOYMENT_SECRET_ENV_NAMES` 与 `SERVER_ONLY_CREDENTIAL_ENV_NAMES` 统一覆盖纯后端驻留的敏感凭据（同步在 `platform_secrets.py:resolve_platform_secrets` 拦截源变量与目标键），`FMP_API_KEY` 保持在上述集合之外，维持沙箱可见性、按值过滤行为与内置 `price_data`、`fundamentals`、`macro` 服务启用表现同今天 `.env` 配置完全一致（在管理接口与审计表中通过 `secret=True` 实现响应掩码与指纹记录）；沙箱 Vault 文件同步链路前置剔除 `SANDBOX_EXCLUDED_FEISHU_VAULT_KEYS` 并由第 1 批清理器完成存量清理。
5. **管理员登录会话鉴权、统一 `DEFAULT_MAX_BATCH` 门禁与探测修订围栏一致**：目录投影（`merge_dalton_key_specs` 及数据库保存行过滤）、存储校验（`store.py`）、连通性探测（`probes.py`）与管理路由（`router.py` 的 `GET`、`PUT`、`/test`）统一共用 `catalog.py:DEFAULT_MAX_BATCH` 常量，并同步执行 `AdminSessionUserId` 与 `resolve_profile()` 权限门禁（免密 `oss` 模式前端渲染静态提示页、后端返回 `403`）；探测已存 `saved` 密文时强制核对 `expected_revision`，所有 `secret=True` 密钥在正常响应、422 校验错误与连通性探测中全部零明文回显。
6. **两份设计职责边界单点归属一致**：本文唯一定义部署级凭据环境变量清单、加密存储、对外读取契约、沙箱注入边界、管理页展示（回调地址取自个人连接设计路由代码常量）、管理员鉴权与仅追加审计；成员 OAuth 回调路由、`state` 状态表与核销、`local` / `supabase` 原会话检查、回调查询串脱敏、个人令牌存储续期及个人连接器能力开关与交付批次统一归属 `docs/dalton/features/google-workspace-official.md`。
7. **后端立即生效、FMP 指纹隔离、SEC 重建前同步、沙箱「管理计算机」重建与云沙箱全量提供商保护一致（§7 复核项 1）**：§1.3 B2/B4、§2.1、§2.2 卡片 A/C、§2.3、§2.4（含 2.4.1 与 2.4.2）、§5.2.1、§5.2.4 步骤 2a–2b 与 §7 编号 1 口径完全一致——后端 `FMPClient` 与 `market_data_provider.py` 无参 `quota_marker_reset()` 统一按 `SHA-256(api_key)[:12]` 指纹隔离缓存与配额并在退役时收敛在途及后续调用；SEC 身份在展开 MCP 配置前同步派生值并经 `dalton_sec/mcp.json` 向沙箱传递 `SEC_USER_AGENT` 与 `EDGAR_IDENTITY`；换钥后存量托管沙箱持有旧值属已知现状，管理页说明「新建或重新创建的工作区电脑使用新密钥」并提供唤起 `openComputersPanel({ view: 'list' })` 的「管理计算机」操作入口（新建计算机或通过「更改规格」重新创建电脑）；保存事务校验合并配置下全部可创建云提供商（含默认提供商及 YAML `sandbox.offered_providers`，零实例同样校验）具备非空密钥，并在存在存量实例时要求 `confirm_cloud_key_rotation` 二次确认；早期迭代的 FMP 代理与运行中沙箱热下发归档于 §9 附录。
8. **`firecrawl_keys` 单一来源密钥池契约与脚本变量对账一致（§7 复核项 2）**：§1.3 B3、§1.7、§2.1、§2.2 卡片 B、§2.3、§3.2、§5.2.1 与 §7 编号 2 完全一致——统一按去空白后的非空环境值判定整池锁定，由 `key_pools` 独占网页写入（普通 `PUT.values` 传入主槽或编号槽返回 `422`），网页写入上限为 16 槽，旧 `.env` 环境完整保留超过 16 槽的连续序列供 `firecrawl.py`、管理页只读展示与探测共用，单事务持锁核验 `expected_revision` 后紧凑重编号并删除尾部行，已存槽位探测同步核验 `expected_revision`；`DALTON_MIGRATE_DRAIN_TIMEOUT_S`、`DALTON_GATEWAY_WAIT_TIMEOUT`、`DALTON_PG_BACKUP_DIR` 等 149 项脚本变量与 39 项 `src/` 及插件增量变量均已在 §1.7 逐类归档。
9. **第 2 批 49 项逐项属性、预算时区优先级、核心版品牌升级与研究总监注册表对齐一致**：§5.2.1 完整覆盖 B2–B4 共 49 项属性与 10 类探测；`DALTON_TIMEZONE` 明确更新自治巡检与采用默认时区的预算日切，已存个人预算行 `timezone` 优先保留；`BRAND_NAME` 在第 4 批随 `public-config` 与 `useCapabilities()` 实现 SPA 主界面即时切换（预编译静态 `/help` 保持构建期中性标题）；`upgrade.sh` 仅自动释放带安装器标记项、保留既有邀请域名，并在解锁前备份 `.env.pre-unlock` 纳入升级失败恢复与版本回退说明；§5.2.3 与步骤 2b 同步对齐 `src/dalton/settings_registry.yaml`（统一 `cos: excluded:admin_session_only`、入口更新为 `/settings?tab=deploymentCredentials`、25 项共用字段补齐 `profiles: [core, everflow]`）。
10. **第 2 批两步开发拆分与回退一致**：§5.2.4 收敛为 `步骤 2a（后端与存储） → 步骤 2b（管理页面与升级说明，切换 DEFAULT_MAX_BATCH=2 并对齐 settings_registry.yaml）`，现已完成开发上线。
11. **第 3 批飞书 Vault 迁移、网关启动拉取与两步实施一致（§7 复核项 3）**：§1.2 A6、§1.3 B1/B5、§2.1、§2.2 卡片 F、§2.3、§2.4 ④、§2.5、§3.2、§5.3 与 §7 编号 3 口径完全一致——新增迁移 `d068_feishu_vault_migration.py`（接当前链头 `d067`）将主管理员 Vault 成对飞书凭据幂等写入 `deployment_settings` 并保留原 Vault 行，`report_delivery.py:642` 收口至 `resolve_feishu_app_credentials()`，解除飞书只读锁后统一按 `env > saved > unset` 取值；渠道网关采用启动拉取 `POST /api/v1/dalton/channels/internal/runtime-credentials`（保留旧 `POST .../feishu-credentials`）加页面 `gateway_hint` 重启提示，拆分为 `步骤 3a → 步骤 3b` 独立交付；双模式运行期热重连移入 §9 留待排期。
12. **第 4 批与声明式归属收口一致（§7 复核项 4–6 + 12-02 调整）**：§1.3 B4/B6、§1.5 D1–D3、§2.1–§2.4、§3.2、§5.4 与 §7 编号 4–6 口径完全一致——部署级凭据统一按 `owner`（a 平台底座 / b 能力开关 / c 插件 `deployment_blueprints` 与搜索清单 / d 模型目录启用厂商）动态过滤，核心版与 Everflow 共用同一套逻辑，零新增数据库迁移（维持 `d069` 链头），沙箱与日志脱敏覆盖全量已知密钥；默认对话与无人值守现金兜底统一经 `resolve_first_available_api_model()` 动态选取首个可用按量 API 模型；核心版 `transcription` 服务采用启动拉取加 `transcription_hint` 重启提示并收紧自定义端点密钥去向隔离；免登录 `GET /api/v1/dalton/public-config` 驱动登录前公开配置；实施按 `步骤 4c'（先做 b、d 类）→ 4a → 4b → 4d → 4e → 4f → 4g（后置 c 类插件与搜索清单迁移）` 推进。

---

## 9. 附录：后续可选增强（留待排期）

> **范围说明**：本附录归档早期设计迭代讨论的高阶隔离与运行期零停机热同步方案。**本附录条目均留待后续独立排期，处于第 1–4 批实施范围之外**。

1. **服务端受限 FMP 代理与沙箱专用运行代数短时令牌（不在本批）**：将 `FMP_API_KEY` 升级为纯后端驻留密钥（同步在 `platform_secrets` 解析、同步与挂载入口拦截源变量名及沙箱别名，并对单人同系统账户 `local` 模式单独界定信任边界）；后端暴露固定指向 `https://financialmodelingprep.com` 的只读受限代理，签发绑定服务端持久化计算机运行代数（`run_epoch`）的专用受众短时令牌（`aud="dalton-fmp-proxy"`），通过固定管理脚本与受保护标准输入在沙箱私有落盘，配合逐请求计算机运行态与归属核验、端点与标量参数白名单、单机限流、区分代理限流与上游配额耗尽的响应码，以及工具输出与后台命令日志的专用令牌脱敏，使多成员共享沙箱环境免于持有原始行情密钥。
2. **运行中工作区电脑单提交点环境热下发与 SSH 信任代数（不在本批）**：在不重启容器或云沙箱的前提下，为运行中的 Docker、Daytona、E2B 计算机设计基于单一原子符号链接或版本指针的环境快照发布协议（使 Python 与 Shell 读取方始终观察到同一已提交修订），并为本机 `local` 与远程 SSH 主机建立独立于网页凭据修订号的持久化主机信任版本，支持运行期中途下发公开配置变更。
3. **沙箱常驻内置 `stdio` MCP 子进程运行期热轮换（不在本批）**：扩展沙箱内 `supervisor_runtime` 的服务依赖指纹与调用锁内版本核对机制，为 `dalton_sec` 等常驻 `stdio` MCP 子进程登记已提交配置快照版本，使其在两次工具调用间隙自动重启并切换至最新环境配置。
4. **存量托管沙箱严格备份排空重建器（不在本批）**：针对希望一次性批量替换全量存量容器与云沙箱创建环境的运维场景，编排「暂停接收新任务 → 严格全量工作区文件备份与完整性校验 → 切换计算机实例引用 → 拆除旧实例及失败回退」的自动化排空迁移工具。
5. **渠道网关运行期双模式热重连（留待排期）**：在 `dalton-channel-gateway` 补齐适配器生命周期销毁与重建能力后，于 `incoming` 租约心跳响应附带 `credentials_revision` 并为无租约的 `outgoing` 模式增加轻量配置版本轮询，使网页轮换机器人凭据或切换网关渠道开关后免重启自动重连。
6. **语音转写服务运行期轮询热轮换与未就绪在线自愈（留待排期）**：为独立核心版 `transcription` 容器引入按 `revision` 的周期版本轮询与已持 `.owner.lock` 单实例锁下的 `AsrJobManager` 工作器原子热替换状态机，使网页修改或补填 Whisper 密钥后免重启容器自动切换工作器。
7. **`/help` 静态帮助站运行期品牌词动态替换（留待排期）**：针对 Astro 构建期预渲染的 `/help/*` 静态页面与 Pagefind 检索索引，设计边缘网关 HTML 模板注入或前端导航栏品牌覆盖机制，使自定义 `BRAND_NAME` 同步作用于静态帮助站标题。
8. **技术支持邮箱与隐私政策链接（`VITE_CONTACT_EMAILS` / `VITE_PRIVACY_URL`）网页表单化编辑（留待排期）**：在第 4 批经 `public-config` 透传服务器 `.env` 配置的基础上，按需在「部署品牌与团队策略」卡片增加可选网页输入框并落库 `deployment_settings`。
