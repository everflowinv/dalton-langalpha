# 部署平稳化设计方案：远程构建、镜像瘦身与双份后端轮换

> **文档状态**：设计方案（待用户确认第 7 节选项后分阶段实施）  
> **适用范围**：Everflow 生产环境（`scripts/dalton/ops/prod/`）与独立核心安装（`scripts/standalone/`，遵循 `docs/dalton/features/standalone-core.md` 双形态架构规范）

---

## 0. 结论与推荐方案（先看这里）

当前生产环境在单台 Apple Silicon Mac 上同时运行线上全部容器与宿主机服务，部署时在同一台机器上串行完成前端编译、后端容器镜像构建，并等待全系统完全空闲后原地重启后端。这带来了两个直接问题：**一是构建期抢占 CPU（中央处理器）与内存拖慢线上服务**（11-29 曾因可用内存跌至 75 MB 触发看门狗巡检脚本 `scripts/dalton/ops/prod/watchdog.sh` 超时重启）；**二是部署必须等进行中的对话与定时任务全部归零，白天很难找到空闲窗口，原地重启还会出现约 30–120 秒的服务中断**。

推荐按 **3 个独立可上线的阶段** 解决，第一阶段单独上线即可消除生产构建负载与无限期空闲等待：

| 议题 | 推荐方案结论 | 预期效果 |
|---|---|---|
| **1. 镜像与前端远程构建** | 利用第二台 Apple M4 Mac（16 GB 内存，经 Tailscale〔基于 WireGuard 协议的组建私有网络工具〕SSH〔Secure Shell，远程安全登录协议〕可达）完成**后端镜像、前端及帮助站静态包、渠道网关产物**的全部编译；构建机只接收干净的 Git（版本控制系统）代码树与公开的 `VITE_*` 前端配置，生产密钥留在生产机；产物经 `zstd`（快速无损压缩工具）压缩与 `rsync --partial`（支持断点续传的文件同步工具）拉回生产机外置 SSD（固态硬盘），核对文件 SHA-256（256 位安全散列摘要）与 Docker（容器引擎）镜像 ID 后加载并执行导入检查；生产机本地构建保留为显式参数 `--local-build` 后备路径。 | 生产机部署期编译 CPU 与 3–5 GB 内存尖峰清零；单次部署准备耗时可控且支持断网续传。 |
| **2. 后端镜像瘦身** | 保持 `backend` 与 `crawler` 共用同一镜像以复用磁盘层；第一阶段在 `scripts/dalton/Dockerfile.dalton` 中为 `uv`（Python 包管理器）启用 `--no-cache` 并清理 `apt`（Debian 软件包管理器）索引列表与 `uv` 缓存；因爬虫第 2、3 层经 Scrapling 0.4.7 传入 `channel: "chromium"`，默认继续安装完整 Chromium，`--only-shell` 保留为显式构建参数选项（`ARG INSTALL_FULL_CHROMIUM=true`，设为 `false` 才仅装 shell）。 | 第一阶段仅清缓存即可缩减约 **600 MB – 1.0 GB**，零行为风险；后续改造 Scrapling 通道后再切换 `--only-shell` 默认。 |
| **3. 两份后端轮换** | 维护两个固定命名的后端容器槽位 `backend-blue`（`127.0.0.1:8001`）与 `backend-green`（`127.0.0.1:8002`），每个槽位挂载各自提交导出的只读源码版本目录（保障代码快进合并时旧后端文件维持原状）；让 `edge` 容器内的 Caddy（支持配置热重载的反向代理与静态网页服务器）同时监听 `:8088`（公网入口）与 `:8000`（本机内部入口，统一承接渠道网关、沙箱回调与看门狗巡检）；新后端以预热状态拉起并通过健康检查后，锁定旧后端停止领取后台任务、放开新后端并执行 `caddy reload` 毫秒级切流；旧后端仅保留存量流式对话与子代理自然跑完后停机回收内存。数据库迁移抽离为独立一次性 `migrate` 容器，常规轮换只执行向前兼容迁移。 | 部署期间 API（Application Programming Interface，应用编程接口）与流式对话**全程保持连通**；异常回退从重启等待 90 秒缩短为 **3 秒热切回旧容器**。 |
| **4. 后端排空模式（开发分支 lane 142）去向** | **合入约 75% 的核心底座，精简移除约 25% 的过渡表与重放补丁**：保留 `dalton_backend_drain` 表（已内置 `target` 槽位主键）、`src.server.ops.drain` 命令行工具、各任务领取点的事务锁门禁及部署脚本有界排空；**移除 `dalton_drain_deferred_triggers` 延迟价格重放表及相关逻辑**（由此直接消除第 3 轮审查的前 2 个高优先级竞态问题），并用约 20 行代码修完其余 3 个高优先级边角（`REPEATABLE READ`〔可重复读事务隔离级别〕一致性状态快照、启动清理保留 `restarting` 重启中状态、`upgrade.sh` 校验容器查询退出码），在第一阶段一并上线。 | 第一阶段立刻将“苦等 159 分钟全空闲”缩短为“最多等 15 分钟有界排空”，且排空接口原样供第二阶段双后端轮换直接调用。 |
| **5. 宿主机服务策略** | **研究宿主、研究数据桥、渠道网关均保持单实例原地切换**（三者分别受 Guidepoint〔专家访谈数据源〕排他文件锁、转写 `.owner.lock` 文件锁和渠道长连接单活租约约束，适合单实例运行）；在边缘 `:8000` 统一代理下，日常纯后端发布期间**渠道网关保持常驻运行**，仅在网关自身代码变更时重启；为研究数据桥补齐重启前排空，将启动就绪超时从 120 秒放宽至 180 秒，并将慢速远端转写对账移至端口监听后异步执行。 | 保持单实例独占锁语义与渠道长连接稳定，消除研究数据桥启动 125 秒触发整次部署回退的问题。 |

---

## 1. 镜像与前端在远程构建

### 1.1 现状与代码依据

当前 `scripts/dalton/ops/prod/deploy_main.sh` 的所有重型编译步骤均在生产机上执行：

1. **后端镜像重建**：当部署前后提交区间（`PRE_FF..TARGET`）改动了 `pyproject.toml`、`uv.lock`、`scripts/dalton/Dockerfile.dalton` 或图表渲染构建输入（`libs/*/pyproject.toml`、`web/package.json`、`web/pnpm-lock.yaml`、`web/chart-render.html` 等，判定函数见 `scripts/dalton/ops/prod/deploy_main.sh:1556-1584`）时，`_rebuild_backend_image_if_needed`（`deploy_main.sh:1690-1873`）在生产机调用 `scripts/dalton/docker_build_backend.sh:119-120`，超时预算为 45 分钟（`BACKEND_IMAGE_BUILD_TIMEOUT=2700`，`deploy_main.sh:63`）。
2. **前端与静态帮助站构建**：每次部署在生产机运行 `(cd web && pnpm install --frozen-lockfile)`（`pnpm` 为前端包管理器，`deploy_main.sh:8645`）与 `scripts/dalton/build_frontend_prod.sh --require-supabase --out-dir ...`（`deploy_main.sh:8668`），内部依次执行 TypeScript（带静态类型的 JavaScript 超集语言）类型检查、Vite（前端打包工具）生产打包（`build_frontend_prod.sh:516`）以及 `docs-site/` 的依赖安装与 Astro（静态文档网站生成框架）全站构建（`build_frontend_prod.sh:540-554`）。
3. **渠道网关构建**：当 `integrations/dalton-channel-gateway/` 发生变化时，`build_gateway_staging`（`deploy_main.sh:3236-3309`）在生产机独立目录内执行 `pnpm install --frozen-lockfile` 与 `node build.mjs`。

这些步骤的峰值内存可达 3–5 GB，直接与生产机的 Colima（macOS 上的轻量级容器虚拟机运行环境）及宿主机守护进程争抢内存和外置盘 I/O（Input/Output，输入输出读写）。

### 1.2 远程构建整体流程与架构一致性

构建机为第二台 Apple M4 Mac（16 GB 内存，经 Tailscale SSH 可达，同样运行 Colima）。整体分工改为**“生产机定版本与验成品，构建机出算力”**：

```mermaid
flowchart LR
    subgraph Prod["生产机 Mac (Apple Silicon)"]
        P1["1. 锁定 TARGET 提交 SHA<br/>提取白名单公开 VITE_* 配置"]
        P2["4. 外置 SSD 暂存目录接收产物<br/>核对文件 SHA-256 与镜像 ID"]
        P3["5. docker load 加载候选镜像<br/>跑 2 分钟离线 Python 导入检查<br/>校验前端与网关产物齐全"]
    end

    subgraph Builder["远程构建机 Mac (Apple M4, 16 GB)"]
        B1["2. 同步干净的 TARGET 代码树<br/>校验平台 linux/arm64"]
        B2["3a. 构建后端候选镜像<br/>(注入 BUILD_GIT_SHA, DIRTY=false)<br/>docker save + zstd 压缩"]
        B3["3b. 构建前端/帮助站 release 目录<br/>与渠道网关 dist 包<br/>tar + zstd 打包并生成 sha256"]
    end

    P1 -->|"SSH 推送 git bundle / 公开构建参数"| B1
    B1 --> B2 & B3
    B2 & B3 -->|"rsync --partial -e ssh (支持断点续传)"| P2
    P2 --> P3
```

1. **架构一致性保障**：
   - 两台机器均为 Apple Silicon 处理器，Colima Linux 虚拟机均为 `linux/arm64`（64 位 ARM 处理器架构，又称 `aarch64`）。（构建机的 Colima 具体内核版本与磁盘空间**待核实**，首次接入时执行 `ssh <builder> 'uname -m && docker info --format "{{.OSType}}/{{.Architecture}}"'` 确认为 `linux/arm64`。）
   - 远程调用 `docker compose build` 时显式固定 `DOCKER_DEFAULT_PLATFORM=linux/arm64`，导出前通过 `docker image inspect --format '{{.Os}}/{{.Architecture}}'` 校验输出为 `linux/arm64`。
2. **构建参数与源码清单哈希一致性**：
   - `scripts/dalton/Dockerfile.dalton:157-177` 强制要求传入 `BUILD_GIT_SHA` 和 `BUILD_GIT_DIRTY`（`true` 或 `false`），并在镜像构建末尾对 `/app/` 下的源码与配置文件计算 SHA-256 写入 `/app/.build_files.sha256`；后端启动时由 `src/dalton/services/openclaw_admin.py:85-191` 核对该清单（若存在差异会将 `/openclaw/health` 中的 `git_dirty` 标为 `True`）。
   - 生产机锁定 `TARGET=origin/dalton/main` 后（`deploy_main.sh:8072`），通过 `git bundle create` 经 SSH 传给构建机检出到干净的临时工作目录（直接基于生产机本地提交打包传输，构建机保持零代码仓库凭据且代码树与生产机 100% 一致），在干净工作树上由 `scripts/dalton/docker_build_backend.sh:69-90` 计算得出 `BUILD_GIT_SHA=<TARGET前8位>`、`BUILD_GIT_DIRTY=false`，构建候选标签 `dalton-langalpha-backend:candidate-<TARGET前12位>`。

### 1.3 传输方式、中断续传与完整性核验

对比常见的镜像跨机传输做法：
- **裸管道 `ssh builder docker save | docker load`**：遇到网络抖动中断后需从头重传，且流式导入缺少独立的落盘摘要复核步骤。
- **自建私有镜像仓库（`registry:2`）**：支持按层增量拉取，但需在两台机器 Colima 的 Docker 守护进程配置内网信任仓库或自签 TLS（Transport Layer Security，传输层加密协议）证书，并多维护一个常驻服务。
- **推荐方案：`docker save + zstd` 压缩归档 + `rsync --partial` 断点续传 + 双重哈希核验**：
  后端镜像仅在 `_backend_image_inputs_changed`（`deploy_main.sh:1556-1584`）命中依赖变更时才构建和传输（日常纯业务代码发布直接复用现有镜像），省去常驻仓库服务与证书维护。具体 4 步核验协议：
  1. **构建机生成压缩包与双摘要**：
     - 读取镜像内容寻址 ID：`EXPECTED_IMAGE_ID=$(docker image inspect --format '{{.Id}}' "$IMAGE_CANDIDATE_TAG")`（格式为 `sha256:<64位十六进制>`）；
     - 导出并多线程压缩：`docker save "$IMAGE_CANDIDATE_TAG" | zstd -T0 -3 -o "$REMOTE_ARCHIVE"`；
     - 记录归档文件本身的 `sha256sum` 至 `<archive>.sha256` 及 `EXPECTED_IMAGE_ID` 至 `<archive>.image_id`。
  2. **断点续传拉回生产机外置盘**：
     - 生产机使用 `rsync --partial --inplace --timeout=60 -e "ssh -o ServerAliveInterval=15" <builder>:<archive>* /Volumes/EveSSD/Dalton/staging/` 拉取到外置 SSD 暂存目录（保持生产机内部系统盘充裕，对齐外置盘挂载路径 `scripts/dalton/ops/prod/colima_launch.sh:6`）。若中途网络闪断，自动重试最多 3 次，每次从已传字节处续传。
  3. **生产机文件级与镜像级双重校验**：
     - 先校验归档文件完整性：`shasum -a 256 -c <archive>.sha256`；
     - 解压导入：`zstd -dc <archive> | docker load`；
     - 核对加载后的镜像 ID：`ACTUAL_IMAGE_ID=$(docker image inspect --format '{{.Id}}' "$IMAGE_CANDIDATE_TAG")`，要求 `ACTUAL_IMAGE_ID == EXPECTED_IMAGE_ID` 完全成立后才删除外置盘暂存归档。
  4. **生产机本机导入检查**：
     - 原样保留 `deploy_main.sh:1781-1872` 的状态机（`deploy_pending_image.state`）、回退标签（`rollback-<PRE_FF[:12]>`）以及具名容器离线导入检查（运行 `BACKEND_IMAGE_IMPORT_CHECK_CODE`，`deploy_main.sh:65, 1797-1801`，耗时仅数秒），确认在生产机真实 Compose（Docker 多容器编排工具）配置下核心模块可正常导入后再切换标签。

### 1.4 前端与渠道网关远程构建及 `VITE_*` 公开配置清单

前端与帮助站每次发布都会重新构建，将它们迁往远程构建机对日常部署减负最明显。

- **安全传递原则**：生产机的完整 `.env` 包含数据库密码、`INTERNAL_SERVICE_TOKEN`、`BYOK_ENCRYPTION_KEY`、`SUPABASE_SECRET_KEY` 等服务端机密，**始终留在生产机本地**。部署脚本在生产机用 Python 环境变量文件（`.env`）解析器仅按白名单提取前端构建所需的公开配置项，通过标准输入传给远程构建机的临时环境文件，构建结束后立即删除。
- **前端构建配置项逐一审计（核对 `scripts/dalton/build_frontend_prod.sh:155-204, 234-298` 与 `docs/dalton/features/deployment-credentials.md:575-620`）**：

| 变量名 | 代码读取位置 | 用途与浏览器可见性 | 可否发往远程构建机 |
|---|---|---|---|
| `APP_ENV`、`DALTON_PROFILE` | `build_frontend_prod.sh:179-184, 234-273` | 决定安装形态（`everflow` 或 `core`），导出为 `VITE_DALTON_PROFILE`，公开写入前端包 | **安全（公开配置）** |
| `BRAND_NAME`、`VITE_BRAND_NAME`、`VITE_BRAND_MARK` | `build_frontend_prod.sh:185-186, 275-293`、`web/.env.dalton:1-2` | 网页标题栏品牌名与图标样式标识，公开展示在登录页与导航栏 | **安全（公开配置）** |
| `DALTON_AUTH_MODE`、`VITE_DALTON_AUTH` | `build_frontend_prod.sh:176-178, 294` | 前端登录流分支标识（生产为 `supabase`），公开打包进前端代码 | **安全（公开配置）** |
| `SUPABASE_URL`、`VITE_SUPABASE_URL` | `build_frontend_prod.sh:188-190, 295`、`web/src/lib/supabase.ts:11` | Supabase（开源身份认证服务）项目公开接口地址，浏览器直连登录必需 | **安全（公开配置）** |
| `SUPABASE_PUBLISHABLE_KEY`、`VITE_SUPABASE_PUBLISHABLE_KEY` | `build_frontend_prod.sh:191-193, 296`、`web/src/lib/supabase.ts:12` | Supabase 面向浏览器设计的公开客户端匿名密钥（Publishable / Anon Key），内联在公开网页 JS（JavaScript，网页脚本语言）产物中 | **安全（公开配置）** |
| `DOCS_SITE_ORIGIN`（回退读 `DALTON_FRONTEND_URL`、`PUBLIC_APP_URL`、`FRONTEND_URL`） | `build_frontend_prod.sh:194-200, 297`、`docs-site/astro.config.mjs:12-21` | 静态帮助站 `/help` 生成规范链接用的公开站点根域名 | **安全（公开配置）** |
| 其他可选公开 `VITE_*` 项（`VITE_HOST_MODE`、`VITE_API_BASE_URL`、`VITE_DALTON_UI`、`VITE_CDN_BASE`、`VITE_DALTON_INVITE_EMAIL_DOMAIN`、`VITE_COOKIE_DOMAIN`、`VITE_CONTACT_EMAILS`、`VITE_PRIVACY_URL`、`VITE_SUPPORT_CONTACT_ENABLED`、`VITE_SENTRY_DSN`〔Sentry 前端错误监控服务的公开上报地址标识〕、`VITE_SENTRY_ENVIRONMENT`） | `build_frontend_prod.sh:169-175`、`web/src/lib/supabase.ts:18`、`deployment-credentials.md:581-612` | Vite 在打包时将所有 `import.meta.env.VITE_*` 静态内联进浏览器包（生产 `.env` 实际设置了其中哪几项**待核实**，按白名单存在即传） | **安全（公开配置）** |
| `SENTRY_AUTH_TOKEN` | `web/scripts/vite-plugins/sentrySourcemaps.ts:24`、`deployment-credentials.md:589` | 构建期上传源码映射符号表（Source Maps）的私有令牌，属服务端敏感凭据（`build_frontend_prod.sh` 默认不从 `.env` 读取） | **保留在生产机本地（列入构建机白名单之外）** |

- **前端与渠道网关产物回传**：
  1. 远程构建机执行 `bash scripts/dalton/build_frontend_prod.sh --require-supabase --out-dir "web/releases/${NEW_FRONTEND_RELEASE_ID}"`，完成后打包压缩并通过 `rsync` 同步至生产机 `web/releases/${NEW_FRONTEND_RELEASE_ID}`；生产机在本地执行毫秒级的 `_finalize_frontend_version_manifest`、`_record_own_frontend_assets`、`_carry_over_hashed_assets`（硬链接补拷上一版静态分块）和 `_is_servable_frontend_release_dir` 校验（`deploy_main.sh:8682-8711`）。
  2. 当 `DEPLOY_GATEWAY=1` 时，远程构建机同步编译 `integrations/dalton-channel-gateway/`（纯 TypeScript 编译与公开依赖安装，零环境变量依赖，见 `deploy_main.sh:3254-3296`），拉回生产机 `.deploy-releases/<id>/` 后，在生产机本地执行 `verify_gateway_release_import`（`deploy_main.sh:3311-3349`）确认与生产机 Node.js（JavaScript 服务端运行环境）版本完全兼容（两台机器宿主机 Node.js 大版本是否一致**待核实**，在导入检查中自动把关）。

### 1.5 远程构建机 Colima 域名解析与拉取配置办法

在 macOS 上同时开启 Tailscale 与 Colima 时，Colima 虚拟机默认使用宿主机网关转发 DNS（Domain Name System，域名系统）请求，常因 Tailscale MagicDNS（Tailscale 内置自动域名解析服务）接管 `100.100.100.100` 或上游解析异常导致虚拟机内查询 `registry-1.docker.io` 失败。按以下步骤在构建机一次性解决：

1. **显式指定 Colima 虚拟机 DNS 服务器（解决域名解析）**：
   编辑构建机 `~/.colima/default/colima.yaml`，在顶层配置 `network.dns` 填入直连可达的公共 DNS（如 `[223.5.5.5, 119.29.29.29, 1.1.1.1]`），执行 `colima restart`，随后运行 `colima ssh -- getent hosts registry-1.docker.io ghcr.io` 验证解析恢复。
2. **打通基础镜像拉取通路（二选一或组合）**：
   - **生产机基础镜像一次性种子导入（立即可用，零外部仓库依赖）**：`scripts/dalton/Dockerfile.dalton:7,20,30` 只依赖 3 个外部基础镜像（`node:24-alpine`、`python:3.13-slim`、`ghcr.io/astral-sh/uv:latest`），生产机本地均已有缓存。首次初始化构建机时，直接从生产机执行 `docker save node:24-alpine python:3.13-slim ghcr.io/astral-sh/uv:latest | zstd -T0 | ssh <builder> 'unzstd | docker load'`，构建机即可直接命中本地基础镜像。
   - **配置守护进程镜像加速或拉取代理（长期自动更新基础镜像）**：在构建机 `~/.colima/default/colima.yaml` 的 `docker.registry-mirrors` 填入可用镜像源，或在 `env:` 中为 Docker 守护进程设置拉取代理；构建阶段保持 `docker_build_backend.sh:79-90` 使用清华 PyPI（Python 官方软件包索引）镜像源（`https://pypi.tuna.tsinghua.edu.cn/simple`），并为构建机 `pnpm` 配置国内镜像源（如 `https://registry.npmmirror.com`）加速前端包安装。

### 1.6 生产机本地构建后备路径

- `deploy_main.sh` 原有的本地构建函数保留不动，新增参数 `--local-build`。
- 默认执行远程构建；若远程构建机连接异常或构建失败，脚本在变更生产容器前直接报错退出并告警（保障白天高峰期生产机内存稳定），值班人员评估当前内存充裕后可显式传入 `--local-build` 走生产机本地构建发布。
- 独立核心安装的 `scripts/standalone/upgrade.sh` 已支持 `--skip-build`（`upgrade.sh:168-170`），同步补充共享的 `--images-tar <file>` 加载与镜像 ID 校验辅助函数（置于共用脚本库供 `deploy_main.sh` 与 `upgrade.sh` 共用）。

---

## 2. 镜像瘦身：浏览器依赖核查与可裁剪清单

### 2.1 各功能模块依赖哪个浏览器（源码级核实）

仓库中共有两类业务镜像涉及浏览器：**后端/爬虫共用镜像**（`scripts/dalton/Dockerfile.dalton`）与**代码沙箱镜像**（`Dockerfile.sandbox`，常规部署不重建，见 `docs/dalton/OPERATIONS.md:144`）。对后端与爬虫镜像内所有无头浏览器调用链逐一核查结果如下：

| 运行容器 | 业务功能 | 代码入口与行号 | 调用的 Python 驱动包 | 启动参数与实际运行的浏览器二进制 |
|---|---|---|---|---|
| `backend` | 工作区 HTML（超文本标记语言）导出 PDF（便携式文档格式） | `src/server/services/pdf_render.py:255-320` → `src/server/services/headless_browser.py:631-776` | `playwright==1.58.0`（Playwright 浏览器自动化库，`pyproject.toml:63`） | `headless=True`（无界面模式）；`_oom_first()`（`headless_browser.py:640-702`）显式调用 `--only-shell` 定位并启动 **`chromium-headless-shell`** |
| `backend` | `ShowWidget`（对话内嵌交互式小组件）服务端渲染与截图 | `src/server/services/widget_render.py:73-79, 133` → `headless_browser.py` | `playwright==1.58.0` | 复用 `headless_browser.py` 单例，启动 **`chromium-headless-shell`** |
| `backend` | 渠道消息图表快照渲染 | `src/dalton/channel_chart_snapshots.py:1252-1368` → `libs/chartkit/chartkit/_renderer.py:498-525` | `playwright==1.58.0`（`sync_api`） | `pw.chromium.launch(...)` 默认 `headless=True`；Playwright 1.58 驱动在 `headless=True` 时固定解析到 **`chromium-headless-shell`** |
| `crawler`（共用后端镜像，`docker-compose.dalton.yml:99`） | Scrapling（网页抓取库）第 2 层动态网页抓取（`AsyncDynamicSession`） | `src/tools/web/inhouse/scrapling_crawler.py:6` → `mcp_servers/_browser.py:87-95` | `playwright==1.58.0`（由 `scrapling[fetchers]==0.4.7` 调起） | Scrapling 0.4.7 默认写入 `channel: "chromium"`，Playwright 1.58 据此解析并启动**完整版 `chromium`**（仅装 `--only-shell` 会启动失败） |
| `crawler`（共用后端镜像） | Scrapling 第 3 层反爬抓取（`AsyncStealthySession`） | `src/tools/web/inhouse/scrapling_crawler.py:7` → `mcp_servers/_browser.py:97-101` | `patchright==1.58.2`（反检测版 Playwright 驱动，`scrapling[fetchers]==0.4.7` 子依赖） | 同上，Scrapling 传入 `channel: "chromium"`，Patchright 1.58.2 解析并启动**完整版 `chromium`** |

> **核实说明**：`docker-compose.dalton.yml:81` 与 `deploy/Dockerfile.dev:122` 注释中提到的 `Camoufox`（基于 Firefox 的反爬浏览器）仅存在于沙箱镜像 `Dockerfile.sandbox:145,157` 所装的 `scrapling[all]==0.4.15` 中；后端 `pyproject.toml:57` 锁定 `scrapling[fetchers]==0.4.7`，仅安装 `playwright` 与 `patchright` 两套 Chromium 驱动，而 `Dockerfile.dalton:118-119` 默认同时下载了**完整桌面 GUI（图形用户界面）版 `chromium-1208`** 和**无界面专用版 `chromium_headless_shell-1208`** 两套浏览器二进制。

### 2.2 可去掉的部分、预估收益与风险评估

（生产机当前 `dalton-langalpha-backend:latest` 的精确总体积与各层大小**待核实**，可通过 `docker image history dalton-langalpha-backend:latest` 读取；以下基于 `Dockerfile.dalton` 与 `uv.lock` 实测数据推算。）

| 序号 | 裁剪项与现状位置 | 具体改法 | 预估减重 | 风险评估与防控办法 |
|---|---|---|---|---|
| **1** | **`uv` 下载解压缓存与 `apt` 包列表残留**（`scripts/dalton/Dockerfile.dalton:50-102, 118-120`） | 为 `uv pip install` 与 `uv sync` 增加 `--no-cache` 参数，并在浏览器安装层末尾追加 `&& rm -rf /var/lib/apt/lists/* /root/.cache/uv` 清理安装期临时索引与包缓存。 | **约 600 MB – 1.0 GB** | **极低风险**：运行期容器直接读取已安装就绪的 `/app/.venv` 环境。 |
| **2** | **（保留参数、默认不裁）完整版 `chromium-1208` 切换为 `--only-shell`**（`scripts/dalton/Dockerfile.dalton:106-129`） | 因 Scrapling 0.4.7 对第 2、3 层爬虫固定传 `channel: "chromium"`，默认继续安装完整 Chromium（`ARG INSTALL_FULL_CHROMIUM=true`）；仅在显式传 `--build-arg INSTALL_FULL_CHROMIUM=false` 时改为 `patchright/playwright install --with-deps --only-shell chromium` 与更新 `tld` 标记文件。 | 启用 `false` 后可再省 **约 450 MB** | **零风险（默认保持完整版）**：待后续在业务/Scrapling 侧去掉 `channel: "chromium"` 后再切换默认。 |
| **3** | **编译工具链隔离（保持 `Dockerfile.dalton` 精简运行层现状）** | 上游 `deploy/Dockerfile.backend:50-51` 在运行镜像中安装了 C/C++ 编译工具链（`build-essential`，含 `gcc`/`g++`/`make` 等约 220 MB）；而 `scripts/dalton/Dockerfile.dalton:24-28` 已保持只装运行库。后续若引入需编译的 C 扩展源码包，统一在独立构建阶段（builder）编译 `/app/.venv` 后复制到运行阶段，使运行镜像始终只保留运行期库文件。 | **保持已省的 ~220 MB** | **零风险**：当前 `uv.lock` 在 `linux/aarch64` 下全部命中预编译二进制包（wheel）。 |
| **4** | **（可选后续）沙箱镜像双份浏览器缓存去重**（`Dockerfile.sandbox:34, 183-185`） | 沙箱镜像独立于日常后端发布，但 `:183-185` 执行 `cp -r /root/.cache/camoufox /home/workspace/.cache/camoufox` 使同一份 Camoufox 在镜像层存了两遍。下次手工重建沙箱镜像时改为安装至 `/usr/local/share/camoufox` 全局只读目录并配环境变量。 | 沙箱镜像减重 **约 300–500 MB** | **低风险**：沙箱内保留 `build-essential`（`:34`）供分析代码按需编译安装 Python 包，仅合并重复浏览器目录。 |
| **保持共用** | **`backend` 与 `crawler` 继续共用同一镜像** | 保持 `docker-compose.dalton.yml:99` 共用 `dalton-langalpha-backend` 镜像：同一宿主机 Docker 自动复用底层镜像层，单镜像只需一次远程传输与一套回退状态机；`backend` 已通过 `agent_config.dalton.yaml:121`（`browser_service_url: http://crawler:8100`）将爬虫浏览器调用全部路由至独立 `crawler` 容器，运行期内存天然隔离。 | — | 保持单镜像架构最简洁稳妥。 |

> **顺带核实项**：上游 `deploy/Dockerfile.dev:25-27, 154-156` 与 `deploy/Dockerfile.backend:24-26, 90` 均包含 `widget-render` 构建阶段（供 `src/server/services/widget_render.py:73-79` 截图使用），而 `scripts/dalton/Dockerfile.dalton:7-19` 目前只构建了 `chart-render`。在远程构建机算力充裕后，可在 `Dockerfile.dalton` 的 `chart-render` 阶段顺手补上 `pnpm run build:widget-render`（共享同一份 `node_modules`，仅多花约 5 秒、几 MB 静态页）。

---

## 3. 两份后端轮换（零中断双槽位切换）

### 3.1 现状连接拓扑与两个必须先解开的耦合点

从代码核查当前生产环境的真实连接关系：
1. **边缘代理到后端**：`edge` 容器（`docker-compose.dalton.yml:144-156`）绑定宿主机 `127.0.0.1:8088:8088`，其 `deploy/dalton/Caddyfile:76, 94, 115` 三处写死 `reverse_proxy backend:8000`，且第 5 行设置了 `admin off`（关闭了 Caddy 热重载管理接口）。
2. **宿主机与沙箱到后端**：`backend` 容器绑定宿主机 `127.0.0.1:8000:8000`（`docker-compose.dalton.yml:49-50`）。共有 4 类客户端直接请求宿主机或网关的 `:8000` 端口：
   - **宿主机渠道网关**（`integrations/dalton-channel-gateway/src/config.ts:144-149`，默认 `http://127.0.0.1:8000`）；
   - **Docker 沙箱容器**（`src/ptc_agent/core/sandbox/providers/docker.py:776-783`，Everflow 形态注入 `host.docker.internal:host-gateway` 访问后端 `:8000` 的下载中继与 LiveFS〔向沙箱挂载实时文件的虚拟文件系统接口〕）；
   - **宿主机看门狗巡检**（`scripts/dalton/ops/prod/watchdog.sh:46, 71`，探测 `http://127.0.0.1:8000/health` 并在连续 3 次失败后执行 `docker restart dalton-langalpha-backend-1`）；
   - **运维与部署脚本**（`deploy_main.sh:242` 等）。
3. **源码目录直接挂载（bind mount）耦合**：`docker-compose.yml:99-119` 与 `docker-compose.dalton.yml:59-62, 122-127` 将生产检出目录的 `./src`、`./libs/*`、`./plugins`、`./workflows`、`./config*.yaml` 等直接挂载进 `backend`（及 `crawler`）容器。若两份后端同时运行且共享同一工作树挂载，执行 `git merge --ff-only` 时会同步改写旧后端容器内的提示词模板、技能文档和延迟导入模块，造成新旧代码混跑。

### 3.2 轮换目标架构与原子切流流程

通过两项轻量改造解开上述耦合，使公网、渠道网关、沙箱与看门狗在**同一次热重载**中原子切换：

1. **按提交导出只读源码目录（隔离新旧后端代码树）**：
   每次部署用 `git archive <TARGET>` 将目标提交代码解压至 `var/dalton/backend-releases/<target_sha>/`（纯跟踪源码约 25 MB，耗时不到 1 秒，保留最近 3 个版本，与前端 `web/releases/` 完全同构）。`backend-blue` 与 `backend-green` 同时加入 `default` 与 `crawl` 网络（对齐 `docker-compose.dalton.yml:64-66, 129-130`），各自以只读方式挂载自己锁定的版本目录（仅共享 `/var/run/docker.sock` 与运行状态目录 `./var/dalton:/app/var/dalton`），旧后端运行期间其代码、模板与技能文件全程保持原状；`crawler` 容器仅在 `src/dalton/crawl_service/`、`mcp_servers/` 或后端镜像变化时按需重启。
2. **`edge`（Caddy）统一承接 `:8088`（公网）与 `:8000`（本机内部）双入口**：
   - `backend-blue` 绑定宿主机 `127.0.0.1:8001:8000`（设 `DALTON_DRAIN_TARGET=blue`），`backend-green` 绑定宿主机 `127.0.0.1:8002:8000`（设 `DALTON_DRAIN_TARGET=green`），方便部署脚本在切流前单独直连新槽位体检。
   - `edge` 容器绑定 `127.0.0.1:8088:8088` 与 `127.0.0.1:8000:8000`，将 `Caddyfile` 的 `admin off` 改为仅监听容器内回环地址 `admin 127.0.0.1:2019`（仅限容器内执行 `caddy reload` 访问），并通过 `import /etc/caddy/dynamic/backend_upstream.caddy` 指向当前在线槽位（`backend-blue:8000` 或 `backend-green:8000`）：
     - `:8088` 站点块保持现有安全策略（剥离外部传入的 `X-Service-Token` / `X-User-Id`、托管 `/srv-releases/current`）；
     - `:8000` 内部站点块仅对宿主机 `127.0.0.1:8000`（及本机容器网关）开放，透传内部服务令牌头并设置 `flush_interval -1` 零缓冲转发至当前活跃槽位。

```mermaid
flowchart TB
    Funnel["Tailscale Funnel 公网流量"] -->|"127.0.0.1:8088"| Caddy8088
    HostClients["宿主机渠道网关 (:8962)<br/>Docker 沙箱 (host.docker.internal)<br/>看门狗 watchdog.sh"] -->|"127.0.0.1:8000"| Caddy8000

    subgraph Edge["edge 容器 (Caddy 2.9, admin 127.0.0.1:2019)"]
        Caddy8088[":8088 公网入口 (剥离内部头 + 静态前端)"]
        Caddy8000[":8000 内部入口 (透传内部头, flush_interval -1)"]
    end

    Caddy8088 & Caddy8000 -->|"caddy reload 毫秒级热切<br/>已建立 SSE 流维持在旧槽位继续传输"| Green["新后端 backend-green (:8002 -> :8000)<br/>挂载 releases/NEW_SHA"]
    Caddy8088 -.->|"存量流式连接继续读完"| Blue["旧后端 backend-blue (:8001 -> :8000)<br/>挂载 releases/OLD_SHA (排空中)"]
    Green & Blue --> Shared[("PostgreSQL (关系数据库) + Redis (内存键值流存储) + MinIO (对象存储) + crawler")]
```

**单次轮换标准 6 步时序**：
1. **前置准备（线上零感知）**：远程构建拉回新镜像/前端/网关产物，导出 `backend-releases/<TARGET>`，核查内存准入余量，运行一次性 `migrate` 容器执行向前兼容迁移。
2. **新槽位受控预热**：先在 PostgreSQL（关系型数据库）的 `dalton_backend_drain` 表对新槽位（假设为 `green`）写入预热挂起标记（`draining=TRUE, reason='warming'`），再启动 `backend-green`。此时 `green` 完成数据库连接池初始化与 MCP（Model Context Protocol，模型上下文协议）注册表加载，并保持后台任务领取挂起状态。
3. **直连健康与版本校验**：部署脚本直连 `http://127.0.0.1:8002/health` 与 `/openclaw/health`，确认返回 HTTP（超文本传输协议）200 且 `git_sha` 为目标版本、`git_dirty=false`。
4. **后台任务交接与边缘原子切流**：
   - 对旧槽位 `blue` 写入排空状态（`drain start --target blue`），触发 `blue` 停止所有新任务领取循环并释放单实例咨询锁；
   - 对新槽位 `green` 解除挂起（`drain stop --target green`），`green` 立即接管所有后台调度循环；
   - 原子更新 `backend_upstream.caddy` 指向 `backend-green:8000`，执行 `docker exec dalton-langalpha-edge-1 caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile`，同步原子切换前端 `web/releases/current` 并完成 `scripts/dalton/ops/prod/check_public_edge.sh` 公网核验（`deploy_main.sh:9062`）。
5. **旧后端排空存量对话与任务**：所有新 HTTP 请求与新后台任务均由 `green` 承接，旧槽位 `blue` 仅专注跑完进程内已启动的流式对话（`LocalRunExecutor`）与后台子代理。
6. **停止旧后端释放内存**：每 15 秒查询旧槽位存量工作数，归零后立即 `docker stop backend-blue` 释放 ~0.8–2 GB 内存（保留容器与上一版源码目录供快速回退）；若到达排空上限（轮换模式下可设为 30 分钟）仍有极少数超长任务，`docker stop` 发送 `SIGTERM`（终止进程系统信号）触发 `src/server/services/runs/restart_drain.py:72-147` 将未完结回合写入 `restart_resume` 队列，由已在线的 `backend-green` 在 5 秒内自动接续执行。

### 3.3 流式对话、重连、取消与跨后端协同处理

1. **网页端与渠道网关进行中的流式对话**：
   - Caddy 执行 `caddy reload` 时，已建立的 HTTP 长连接（SSE〔Server-Sent Events，服务端单向流式事件推送〕与 WebSocket〔全双工长连接通信协议〕）保持在旧后端 `blue` 上继续传输直至该回合结束。
   - **中途断网重连**：若浏览器在切流后刷新页面或网络切换，重连请求 `GET /api/v1/threads/{id}/messages/stream` 会落到新后端 `green`。由于实时流缓冲在共享的 Redis（内存键值与流数据存储）消息流 `workflow:stream:{thread_id}:{run_id}` 中（`src/server/AGENTS.md:16`），`green` 直接从游标续读并推送，用户端无感续接。
   - **渠道网关在纯后端发布期间保持常驻连线**：渠道网关请求 `http://127.0.0.1:8000`（现由 `edge` 内部入口代理），切流后网关存量 SSE 流继续在 `blue` 读完，新收到的飞书/微信/Discord 消息自动经 `:8000` 发往 `green`。若本次同步更新了网关代码（`DEPLOY_GATEWAY=1`），网关重启后通过 `recover?mode=watch_reconnect`（`integrations/dalton-channel-gateway/src/orchestrator.ts:8373-8395`）与 `/messages/replay`（`:5270, 5364`）从 PostgreSQL 检查点恢复完整输出。
   - **中途点“停止”或发“插话”**：请求落到 `green` 后，取消信号经 Redis 发布订阅通道（Pub/Sub）由 `blue` 的 `TurnCancelListener`（`src/server/app/setup.py:925-931`）接收执行；插话写入共享 PostgreSQL 表，由 `blue` 在下一模型步前读取。
   - **存活锁隔离保护**：旧后端运行中的回合持有 `WriterGuard` 的 PostgreSQL 会话级咨询锁（`src/server/services/writer_guard.py:1-15, 83-91`，在 `setup.py:778-786` 中只要使用同库 PostgreSQL 检查点即自动开启），因此新后端 `green` 启动时的 `RecoveryScanner`（`src/server/services/runs/recovery.py:198-260`）通过非阻塞会话咨询锁 `pg_try_advisory_lock` 探测到该锁仍由旧后端持有时直接跳过，仅接管真正失去进程锁的孤儿回合。

### 3.4 两份后端并存时后台循环谁来跑

全面清点 `src/server/app/setup.py` 中启动的所有后台循环，在两份后端短暂并存期间的并发机制与交接规则如下：

| 后台服务类别 | 具体循环与代码位置 | 现有跨进程防重机制 | 两份后端并存时的风险点 | 轮换方案控制策略 |
|---|---|---|---|---|
| **定时任务调度** | `AutomationScheduler`（`src/server/services/automation_scheduler.py:249-260`、`src/server/database/automation.py:1140`） | PostgreSQL 事务 + 行级排他锁跳过已锁行（`FOR UPDATE SKIP LOCKED`）原子领取 | 若新旧同时跑，旧后端有 50% 概率抢走新到期任务并用旧版代码/工具执行 | **排空锁门禁 + 主动停循环**：`blue` 进入排空即刻停止轮询，由 `green` 100% 独占领取 |
| **实时价格与涨跌幅触发** | `PriceMonitorService`（`src/server/services/price_monitor.py:838-1050`）、Dalton 涨跌幅（`src/dalton/autonomy/price_trigger.py:610-695`） | Redis 去重锁 + PostgreSQL 唯一约束与原子更新 | 旧后端若继续监听行情，会抢先消费当天触发名额并在旧容器执行 | `blue` 进入排空时停止 `PriceMonitorService`（复用已有的 `restart_drain._stop_turn_starters` 机制，`restart_drain.py:149-164`），行情触发无缝交由已在线的 `green` |
| **定时唤醒** | `WakeupSweeper`（`src/server/services/wakeups/sweep.py:91`、`database/wakeups/fire.py:66,251`） | 条件 `UPDATE ... RETURNING` 原子推进并写入出站事件表 `hook_outbox` | 同上，到期唤醒应在新版后端开启新回合 | `blue` 排空中挂起唤醒扫描，由 `green` 独占触发 |
| **出站钩子队列** | `HookOutboxDrainer`（`src/server/services/hook_outbox.py:250`、`database/runs/outbox.py:362`） | `FOR UPDATE SKIP LOCKED` + 租约过期重领 | **关键风险**：`setup.py:850-851` 明确指出，未注册的 `hook_type` 被领走后会连续拒绝确认并退回重试（`nack`）直至标为永久失败（`dead` 状态）！若新版本新增了 `hook_type`，旧后端继续抢队列会破坏新任务 | 切流时 `blue` 停止 `HookOutboxDrainer` 新任务领取（已领在途任务跑完或租约到期），所有新出站事件由注册了完整新版执行器的 `green` 消费 |
| **确定性数据任务调度** | `run_data_task_scheduler_loop`（`src/dalton/data_jobs/scheduler.py:114, 214-220`） | 单实例 PostgreSQL 会话咨询锁 `pg_try_advisory_lock` 选主 | 旧后端持有咨询锁期间，新后端每 15 秒尝试获取会跳过，排空期仍由旧后端调度 | `blue` 检测到自身槽位进入排空时，主动调用 `release_scheduler_lock`（`scheduler.py:196-212`）让出领导者锁，`green` 在 15 秒内自动当选接管 |
| **录音转写对账** | `run_transcription_reconciliation_loop`（`src/dalton/services/transcriptions.py:3143-3166`） | 幂等状态更新 | 两份同时向宿主机桥接发起双倍对账轮询 | `blue` 排空时取消该后台协程，仅 `green` 运行 |
| **其他维护与垃圾回收扫描器** | `_REDIS_BACKGROUND_SINGLETONS` 16 项（`setup.py:136-185`）、`FailureNoticeSweeper`（`failure_receipts.py:2329`）、`RedisDiagnosticsService`（`redis_diagnostics.py:85`）、`run_chat_upload_cleanup_loop`（`chat_uploads.py:4507`）、`integration_background.py:22-39`、`data_map/health.py:1654`、`watchlist/reconciler.py:1495` | 均内置 PostgreSQL `FOR UPDATE SKIP LOCKED`、状态条件更新或 `pg_try_advisory_lock` | 幂等安全；`failure_receipts.py:200-207, 542-600` 的本地暂存文件按执行 UUID（通用唯一识别码）命名，仅数据库确认终态后删除 | 保持数据库行锁与咨询锁兜底；`green` 在 `warming` 预热阶段暂缓启动后台写入型扫描器，切流放行后再启动 |

### 3.5 数据库迁移与两版代码并存规则

1. **迁移与容器启动解耦（生产与独立核心统一）**：
   当前生产 `docker-compose.dalton.yml:34` 使用 `scripts/dalton/docker_entrypoint_dalton.sh:15-21` 在每次容器启动时跑双链 Alembic（数据库表结构迁移工具）迁移，既拉长了容器就绪时间（`deploy_main.sh:1896` 注释记录需 90 秒以上），也把表变更与进程启动绑在了一起。
   轮换方案对齐 `docker-compose.core.yml:140-159, 183`，将 `backend-blue` 与 `backend-green` 的入口改为纯启动应用服务，统一在拉起新后端前由部署脚本运行一次性 `migrate` 服务，**直接共用 `scripts/standalone/migrate.sh:49-80`**（该脚本已实现用 `pg_try_advisory_lock` 轮询加锁，保障迁移中的 `CREATE INDEX CONCURRENTLY` 并发建索引顺畅执行）。
2. **向前兼容迁移准则（扩展—收缩原则）**：
   在 `migrate` 执行完毕到旧后端排空停机的窗口内，旧版后端仍在读写升级后的数据库，因此**常规滚动轮换部署只包含向前兼容迁移**：
   - **可直接滚动发布的变更**：新建表；新增可空列（`NULL`）或带常量默认值（`DEFAULT`）的列；在 `autocommit_block()` 中并发建索引（`CREATE INDEX CONCURRENTLY`）；以 `NOT VALID` 添加外键或检查约束并在切流稳定后单独运行 `VALIDATE CONSTRAINT`（沿用 `OPERATIONS.md:91` 中数据库迁移版本 `d049` 的做法）；双表过渡（沿用 `standalone-core.md:104` 中迁移版本 `d046` 新建缓存表并保留旧表供旧后端读写的做法）。
   - **走维护停机窗口的变更**：删表、删列、重命名表或列、修改列类型（`ALTER COLUMN TYPE` 会锁表重写）、新增无默认值的 `NOT NULL` 约束。此类变更优先拆分为“先加新列兼容上线、下一版再删旧列”两步；确需单次执行的，在部署时传入 `--downtime-migrate`（停机迁移模式），按“排空并停旧后端 → 跑备份与迁移 → 起新后端 → 切流”顺序执行。

### 3.6 内存容量核算、现网取数方法与准入保护

1. **内存账面与实际物理占用分析**：
   - 据仓库编排注释记录（`docker-compose.dalton.yml:39-47`、`agent_config.dalton.yaml:38, 106-114`）：Colima 虚拟机配置为 **10 GB 内存 + 4 GB Swap（磁盘交换分区）**（当前线上实时分配值**待核实**）；`backend` 容器硬上限 `mem_limit: 6g`（默认单进程 `--workers 1`，见 `docker-compose.dalton.yml:38` 与 `server.py:58-61`），**单份 `backend` 进程常驻物理内存（RSS，Resident Set Size）约为 0.7–0.8 GB**，叠加活跃对话与偶发 PDF/图表快照浏览器后日常约在 **0.8–2.2 GB**（`/dev/shm: 1gb`〔内存共享文件系统〕按实际写入页占用，空闲为 0 MB）。
   - 同机 Colima 内其余常驻容器：`postgres:18`（约 0.4–0.8 GB）+ `redis:7-alpine`（约 0.1–0.3 GB）+ `minio`（上限 0.5 GB）+ `crawler`（空闲约 0.15 GB，抓取峰值上限 2 GB）+ `edge`（约 0.05 GB）+ 活跃沙箱容器（每个上限 3 GB，空闲 50 分钟自动停止）。
   - **核心结论**：将前端与镜像编译迁往远程 M4 后，生产机卸下了部署期 3–5 GB 的编译峰值；双后端仅在切流排空期短暂并存（空闲时不到 1 分钟即停掉旧后端，繁忙时旧后端不再接新活、内存只降不升），**额外内存开销仅为新后端预热后的 ~0.8–1.2 GB**，正常负载下 10 GB Colima 足以承载。唯一需防范的是“多个沙箱与爬虫恰在同时满载，Colima 剩余可用内存不足 1.5 GB”的极端时刻。
2. **现网实测取数命令（上线阶段二前在生产机只读采集）**：
   ```bash
   # 1. 查看宿主机总物理内存与实时内存压力
   sysctl hw.memsize && memory_pressure | tail -n 15
   # 2. 查看 Colima 虚拟机分配规格与内部 Linux 可用内存 (MemAvailable) 及 Swap 使用量
   colima list && colima ssh -- free -m
   # 3. 查看各运行中容器的实时 RSS 内存与进程数
   docker stats --no-stream --format 'table {{.Name}}\t{{.MemUsage}}\t{{.MemPerc}}\t{{.PIDs}}'
   ```
3. **部署脚本自动内存准入守卫**：
   `deploy_main.sh` 在拉起新后端槽位前，读取 `colima ssh -- awk '/MemAvailable/ {print int($2/1024)}' /proc/meminfo`：
   - 当 `MemAvailable >= 1800 MB`（可通过 `DALTON_ROLLING_MIN_AVAIL_MB` 覆盖）时，直接执行双份后端零中断轮换；
   - 当低于阈值时，先对旧后端开启有界排空等待最多 3 分钟观察内存回落；若仍不足，自动退回“排空停旧后端 → 拉起新后端”的单份串行模式，确保系统始终工作在安全内存水位内。

### 3.7 失败回退路径

1. **切流前任何步骤失败**（远程构建失败、`migrate` 前校验不过、新后端 `/health` 超时）：`edge` 的 `:8088` 与 `:8000` 始终指向旧后端，旧后端未进入排空；直接停止并删除新槽位容器、清除新槽位 `warming` 行，**线上服务全程零中断**。
2. **切流后验证失败**（如前端切换或 `check_public_edge.sh` 公网探测未通过）：此时**旧后端容器仍在运行中**（仅暂停了后台领取），回退只需：① 封禁新槽位后台领取 → ② 解除旧槽位排空恢复其后台循环 → ③ 将 `web/releases/current` 与 `backend_upstream.caddy` 指回旧槽位并执行 `caddy reload` → ④ 停止新槽位容器。由于常规轮换只含向前兼容迁移，旧代码可直接继续读写当前数据库，**整个回退在 3–5 秒内完成**。

---

## 4. 后端排空模式（开发分支 lane 142）的去向与收尾建议

对照 `.agy/lane142/TASK_r1.md`、`.agy/lane142/reply_r3.md`、`.agy/lane142/review_r3_codex.md` 与 `.agy/lane142/lane142.diff`（共 6,511 行改动），明确裁决哪些直接复用到轮换架构、哪些精简移除，以及第 3 轮审查剩余的 5 个多 worker（工作进程）并发边角如何归宿。

### 4.1 保留与移除清单

1. **直接保留并合并的部分（构成阶段一减负与阶段二轮换的共同底座）**：
   - **排空状态表 `dalton_backend_drain`**（`.agy/lane142/lane142.diff:1636-1660`）：表结构已按 `target TEXT PRIMARY KEY` 设计，阶段一使用 `'default'`，阶段二直接按 `'blue'` 与 `'green'` 两个槽位读写。
   - **排空状态管理与命令行接口（CLI，Command-Line Interface）`python -m src.server.ops.drain`**（`lane142.diff:1788-2609, 3217-3484`）：包含 `start`、`status`（繁忙对话、子代理、执行中定时任务、已领取 outbox 通知计数与中断清单）、`stop`、PostgreSQL 原生部署心跳与租约宽限期。
   - **各自动领取点的事务级共享锁门禁 `is_draining_in_txn`**（`lane142.diff:1456-1563, 1570-1595, 1705-1779, 3149-3209`）：覆盖定时任务、容量重试恢复、电脑就绪恢复、股价触发、行情目标预警、定时唤醒与 `hook_outbox` 中的唤醒/行情通知领取。
   - **部署脚本有界排空流程**（`deploy_main.sh` 与 `scripts/standalone/upgrade.sh`）：备份与构建移至排空前，默认最多排空 15 分钟后继续并打印中断明细，保留 `--wait-full-idle` 选项。
2. **精简移除的部分**：
   - **移除 `dalton_drain_deferred_triggers` 表（`lane142.diff:1661-1676`）、`record_deferred_price_trigger` 与 `claim_deferred_price_triggers`（`lane142.diff:2616-2806`）以及 `src/server/services/price_monitor.py` 中的排空写表与锁释放逻辑（`lane142.diff:3545-3616`）**。
   - **理由**：这套“排空期把普通股价命中暂存到新表、恢复后再重放”的机制，原本是为了修补“单后端排空 15 分钟期间行情暂挂、恰遇股价瞬时触线又回落”的边角情况。在阶段二双后端轮换下，新后端先上线接管实时价格监控、随后旧后端才进入排空，行情监听全程连续在线；在阶段一单后端过渡期，普通价格任务与 Dalton 涨跌幅任务统一在排空中跳过当次领取（排空结束后若价格仍满足条件即自然触发），省去约 220 行跨表同步逻辑。

### 4.2 第 3 轮审查剩余问题在新方案中的逐条核对

| 审查项（引用 `.agy/lane142/review_r3_codex.md`） | 问题描述 | 在上述方案中的归宿与处理方式 |
|---|---|---|
| **高 1**（`price_monitor.py:895`） | 普通股价领取因排空返回 `None` 后二次查排空状态，若排空恰在两次查询间解除，该次命中漏记 | **随移除 `dalton_drain_deferred_triggers` 连根消除**：`claim_price_firing` 已在同一事务内通过 `is_draining_in_txn` 串行判断，排空中仅返回 `None` 并释放 Redis 去重锁，排空解除后下一次行情轮询照常触发。 |
| **高 2**（`backend_drain.py:953`） | 延迟价格重放只检查显式冷却秒数，绕过了默认「下个交易日」冷却规则导致当天重复执行 | **随移除 `claim_deferred_price_triggers` 连根消除**：所有价格触发始终只走原有的单一实时领取路径。 |
| **高 3**（`backend_drain.py:1092`） | `get_drain_status` 分开查询 `conversation_threads` 和 `hook_outbox`，若已领取的唤醒在两次查询间启动对话并完成投递确认（ACK，Acknowledgment），两处可能都读到 0 误判空闲 | **阶段二轮换仍调用 `get_drain_status` 判定旧后端停机时机，修复仅需 3 行**：在 `get_drain_status` 读取各项繁忙计数与明细外层包一个 `REPEATABLE READ READ ONLY` 只读事务块，使所有表读取共享同一数据库时间点快照。 |
| **高 4**（`setup.py:974`、`backend_drain.py:786`） | 任意启动的 worker 执行 `clear_expired_drain` 都会清掉本槽位及 `default` 的 `phase='restarting'` 排空行，旧 worker 异常重启或另一槽位启动时可能提前恢复领取 | **修复约 6 行**：① `setup.py` 启动调用改为 `clear_expired_drain(clear_restarting=False)`，启动钩子仅清理租约已过期（`lease_expires_at <= NOW()`）或部署心跳超时的孤儿行，正常重启/轮换统一由部署脚本按 `--target` 与 `--drain-id` 显式执行 `stop`；② 当配置了具体槽位（`blue`/`green`）时，清理范围仅限该槽位自身。 |
| **高 5**（`upgrade.sh:2178`） | 独立核心 `upgrade.sh` 忽略 `compose ps` 退出码，探测超时时误当成后端已停而跳过排空 | **修复约 8 行**：捕获 `compose_cmd_timeout 10 ps` 的退出码，非零时重试最多 3 次，确认失败时报错中止升级。 |
| **中 1、中 2、低 1**（`deploy_main.sh:8102, 7920`、`OPERATIONS.md:87`） | `mark-restarting` 计入单调时钟剩余预算；首次上线只读回退 SQL（结构化查询语言）补齐已领取 outbox 通知明细；运维手册对齐备份复用说明 | **顺手一并修完（合计约 15 行）**。 |

**收尾结论**：基于 `lane142.diff` 移除 `dalton_drain_deferred_triggers` 相关块，补齐高 3、高 4、高 5 及三处中小项修正后，直接纳入**第一阶段**合入上线。

---

## 5. 宿主机服务的重启与排空策略

生产机宿主机上由 macOS `launchd`（系统服务守护管理器）托管的服务共涉及研究宿主、AlphaEngine MCP、研究数据桥与渠道网关（`scripts/dalton/ops/prod/deploy_main.sh:42-58`、`docs/dalton/OPERATIONS.md:168-179`）。逐项核查结论为：**全部采用单实例原地切换方案，并为研究数据桥补齐排空与启动异步化**。

| 宿主机服务与监听地址 | 现有重启机制与代码位置 | 为何采用单实例方案 | 本方案改进点 |
|---|---|---|---|
| **研究宿主 `com.dalton.research-host`**（`127.0.0.1:8951`） | 仅在传 `--bridge` 或 `--research-host` 时重启；已具备 `POST :8951/admin/drain` 排空等待 `in_flight == 0`（30 秒预算）、新 PID（进程标识符）核对、`:8951/healthz` 校验及失败自动恢复接单（`deploy_main.sh:5363-5558, 8763-8828`）。 | 持有 Guidepoint 令牌刷新的排他归属锁（`owner_lock_held`），同机启动第二实例会因锁冲突进入 `standby` 待机态；日常常规发布保持该进程常驻运行。 | **保持现状**（现有排空与回退闭环已完备）。 |
| **AlphaEngine MCP `com.dalton.alphaengine-mcp`**（`127.0.0.1:8950`） | 仅在传 `--bridge` 且已在 `launchd` 加载时重启并校验只读 `tools/list`（`deploy_main.sh:8830-8845`）。 | 绑定宿主机桌面会话与 macOS 钥匙串登录态，仅在桥接升级时偶发重启，耗时数秒。 | **保持现状**。 |
| **研究数据桥 `com.dalton.researchdata-bridge`**（`127.0.0.1:8960`） | 仅在传 `--bridge` 时 `launchctl kickstart -k` 重启，以单次 35 秒、总计 120 秒预算轮询 `:8960/healthz` 要求 `ok: true` 且 `server_version != "unknown"`（`deploy_main.sh:47-48, 5560-5603, 8847-8861`）。 | 启动时需独占转写任务目录排他锁 `.owner.lock`（`scripts/dalton/researchdata_bridge.py:22246-22268`；若锁仍由旧进程持有，新进程会将 `_asr_startup_lock_failed` 置为 `True` 并对后续转写返回 HTTP 503〔服务暂时不可用〕），同时管理宿主机数据任务进程组账本（`:22717-22721`）。 | **单实例原地重启 + 3 项定向改进**（见下方说明），彻底解决启动 125 秒超过 120 秒预算回退的问题。 |
| **渠道网关 `com.dalton.channel-gateway`**（`127.0.0.1:8962`） | 仅在网关代码树变更或传 `--gateway` 时，在 `.deploy-releases/<id>/` 预构建后原子切换 `.deploy-current` 符号链接并 `kickstart -k` 重启（`deploy_main.sh:3236-3430, 8973-9029`）。 | 维持飞书、Discord 长连接与微信会话，同时运行两份会导致同一机器人账号重复建连被平台断开及消息重复；代码已通过 `GatewayLeaseManager`（`integrations/dalton-channel-gateway/src/gateway-lease.ts:8-11`，45 秒租约）与数据库世代锁（`src/dalton/database/channel_gateway.py:9`）强制单活。 | **保持原子符号链接切换**：① 日常纯后端发布期间，依托第 3 节 `edge` `:8000` 内部代理，**渠道网关保持常驻连线**；② 网关代码变更时，编译移至远程构建机，本机切换重启仅需 2–5 秒并通过 `watch_reconnect` 自动恢复会话跟踪。 |

### 研究数据桥“启动 125 秒超过 120 秒预算回退”的根因与改进

核查 `scripts/dalton/researchdata_bridge.py:30510-30545` 与 `:29445-29456`：桥接进程在调用 `asyncio.start_server`（`:30541` 打开 `:8960` 端口）**之前**，在主协程中串行执行了 4 个重步骤：① 拉起 `researchdata_mcp.py` 子进程执行 `stdio`（标准输入输出管道）初始化获取 `server_version`（`:30512` → `:10282-10309`）；② **同步阻塞**获取 `.owner.lock` 并恢复所有未完成的录音转写任务 `initialize_asr_on_startup()`（`:30519` → `:22246-22272`）；③ 扫描宿主机进程表清理遗留数据任务进程组（`:30522`）；④ 初始化 AlphaEngine 状态（`:30526`）。当生产机刚跑完本地镜像/前端构建导致内存紧张与外置盘繁忙时，Python 模块冷导入叠加子进程初始化与转写恢复很容易超过 120 秒（如曾实测耗时 125 秒），触发整次部署回退。

**三项改进措施（纳入第三阶段）**：
1. **远程构建消除宿主机资源争抢**（第一阶段上线后即生效，冷启动耗时大幅回落）；
2. **补齐桥接重启前有界排空**：在 `deploy_main.sh:8847` 重启 `researchdata-bridge` 前，复用 `wait_backend_idle.sh:306-330` 已有的 `:8960/admin/drain` 协议先发起有界排空（默认 30 秒），让在途的向量嵌入（`/embed`）或资料入库请求平稳完成；
3. **启动非阻塞化与预算放宽**：在 `researchdata_bridge.py:30519` 监听前仅同步获取 `.owner.lock` 排他锁（保持单实例锁语义），将耗时的未完结转写任务远端恢复移至 `start_server` 之后的后台任务中执行；同时将 `deploy_main.sh:47` 的 `DALTON_BRIDGE_WAIT_TIMEOUT` 默认值从 `120` 秒调整为 `180` 秒。

---

## 6. 分阶段实施计划

### 第一阶段：远程构建 + 镜像瘦身 + 收敛版后端排空（可独立上线，立刻减轻生产负担）

- **目标**：把生产机上的后端镜像构建、前端/帮助站构建、渠道网关构建全部迁至远程 M4 Mac；后端镜像瘦身约 1 GB+；合入精简后的后端排空模式，使日常部署将编译算力完全交由构建机承担，并将部署等待收敛在 15 分钟有界排空窗口内。
- **改动文件范围**：
  - `scripts/dalton/ops/prod/remote_build.sh`（新增）：远程构建机预检、干净代码树同步、白名单公开 `VITE_*` 提取、远程构建后端候选镜像/前端包/网关包、`zstd + rsync --partial` 断点续传拉回外置盘、文件 SHA-256 与镜像 ID 核验；
  - `scripts/dalton/ops/prod/deploy_main.sh`：接入远程构建流程，新增 `--local-build` 后备参数，合入有界排空调用（默认 15 分钟）与 `--wait-full-idle` 开关；
  - `scripts/dalton/Dockerfile.dalton`：`uv` 安装加 `--no-cache`，清理 `apt` 列表与 `uv` 缓存；浏览器默认继续安装完整 Chromium（保留 `ARG INSTALL_FULL_CHROMIUM=true`，显式传 `false` 才仅装 `--only-shell`）；`widget-render` 静态页**后续再做**（本轮不补，组件截图仍从检出目录取页面）；
  - 数据库迁移版本 `src/dalton/migrations/versions/d066_backend_drain.py`、`src/server/database/backend_drain.py`、`src/server/ops/drain.py` 及各任务领取点钩子（合入开发分支 lane 142 核心排空底座，移除 `dalton_drain_deferred_triggers`，修完第 4.2 节的高 3/4/5 及中小项）；
  - `scripts/standalone/upgrade.sh` 与共用镜像校验辅助函数：合入有界排空与预构建镜像包校验；
  - `docs/dalton/features/deployment-credentials.md`、`docs/dalton/OPERATIONS.md`、`scripts/dalton/dalton_paths.txt`、`scripts/dalton/check_hooks.sh` 及对应单测/集成测试。
- **验收方法**：
  1. 在 M4 构建机跑通后端镜像、前端包、网关包完整构建，记录构建时长与瘦身前后 `docker images` 体积对比；
  2. 模拟传输中途断开 `rsync` 连接，验证重跑可续传且 SHA-256 与镜像 ID 校验严密；验证构建机仅保留公开构建配置；
  3. 用瘦身后的镜像实测 `crawler` 第 2/3 层网页抓取、PDF 导出、`ShowWidget` 截图与渠道图表快照；
  4. 执行 `ruff`、`check_hooks.sh --strict`、单测及真实 PostgreSQL 排空并发集成测试，随后上线生产完成一次真实发布，观察生产机部署全程内存余量。
- **回退办法**：
  - 需在生产机本地构建时加 `--local-build`；
  - 仅装无头 shell 试验瘦身时可显式传 `--build-arg INSTALL_FULL_CHROMIUM=false`（默认 `true` 安装完整 Chromium）；
  - 排空等待需走全空闲等待时传 `--wait-full-idle`。

### 第二阶段：两份后端（`blue`/`green`）零中断轮换 + 独立 `migrate` 服务 + 边缘双端口热切

- **目标**：实现部署期间 API 与流式对话全程连通、后台循环按槽位平滑交接、故障 3 秒热切回旧后端。
- **改动文件范围**：
  - `docker-compose.dalton.yml`（或叠加编排文件）：新增一次性 `migrate` 服务（复用 `scripts/standalone/migrate.sh`），定义 `backend-blue`（`127.0.0.1:8001:8000`）与 `backend-green`（`127.0.0.1:8002:8000`），改为挂载按提交导出的只读目录 `var/dalton/backend-releases/<sha>`；`edge` 新增映射 `127.0.0.1:8000:8000` 并挂载动态上游配置目录；
  - `deploy/dalton/Caddyfile`：开启容器内回环管理接口 `admin 127.0.0.1:2019`，抽离动态上游片段，新增 `:8000` 本机内部反向代理块；
  - `src/server/database/backend_drain.py`、`src/dalton/data_jobs/scheduler.py`、`src/dalton/services/transcriptions.py`：支持新槽位 `warming` 预热挂起启动，旧槽位进入排空时主动停止后台领取循环并释放 `dalton_data_task_scheduler` 领导者咨询锁；
  - `scripts/dalton/ops/prod/deploy_main.sh` 与 `scripts/dalton/ops/prod/watchdog.sh`：加入 Colima `MemAvailable` 内存准入守卫、双槽位轮换编排、`--downtime-migrate` 停机迁移模式，以及看门狗按当前活跃槽位重启容器；
  - `scripts/standalone/upgrade.sh`：同步提供可选的双容器轮换升级路径。
- **验收方法**：
  1. 在隔离栈同时保持活跃网页 SSE 流式对话与渠道网关流式对话，执行轮换部署，验证存量对话连续输出、新对话立即路由至新后端、定时任务准确单次领取；
  2. 验证 Docker 沙箱经 `host.docker.internal:8000` 访问 LiveFS 与下载中继在切流前后正常；
  3. 注入新后端 `/health` 失败与公网校验失败，分别验证切流前无损中止与切流后 3 秒热切回退。
- **回退办法**：
  - 单次部署异常：执行回退命令在 3 秒内将 `backend_upstream.caddy` 与 `web/releases/current` 指回仍在运行的旧后端槽位并 `caddy reload`；
  - 架构级回退：还原 `docker-compose.dalton.yml` 与 `Caddyfile` 为单 `backend` 直绑 `127.0.0.1:8000` 模式。

### 第三阶段：宿主机研究数据桥排空与启动异步化 + 远程构建机磁盘自动清理

- **目标**：消除 `--bridge` 部署时研究数据桥启动慢引发的超时回退，实现远程构建机无人值守空间自洁。
- **改动文件范围**：
  - `scripts/dalton/researchdata_bridge.py`：监听前仅同步获取 `.owner.lock`，将未完结转写任务远端恢复移入监听启动后的后台协程；
  - `scripts/dalton/ops/prod/deploy_main.sh`：重启研究数据桥前增加 `:8960/admin/drain` 有界排空（30 秒），默认 `DALTON_BRIDGE_WAIT_TIMEOUT` 提升至 `180` 秒；
  - `scripts/dalton/ops/prod/remote_build.sh`：构建成功后自动保留构建机最近 3 个候选镜像并清理悬空层与旧压缩包。
- **验收方法**：在存量未完成转写任务与模拟慢速子进程初始化下执行 `deploy_main.sh --bridge`，验证排空、重启与健康检查一次通过。
- **回退办法**：回退桥接提交并通过 `launchctl kickstart -k gui/$(id -u)/com.dalton.researchdata-bridge` 恢复。

---

## 7. 待用户决定的问题

请确认以下 5 项决策（每项第一条为推荐方案，确认后即可按第 6 节启动第一阶段开发）：

1. **远程构建机（M4 Mac）不可达或构建失败时的默认行为**
   - **选项 A（推荐）**：**默认中止部署并告警，保持线上原样不动**；确需紧急在生产机本地构建时，由执行者显式传入 `--local-build`。好处是彻底防止白天高峰期因 Tailscale 临时断连而静默退回生产机本地构建、再次引发生产内存吃紧。
   - **选项 B**：远程连接失败时自动退回生产机本地构建。

2. **后端镜像从构建机传往生产机的方式**
   - **选项 A（推荐）**：**`docker save + zstd` 压缩包 + `rsync --partial` 断点续传至生产机外置 SSD**，校验文件 SHA-256 与镜像 ID 后 `docker load`。无需维护常驻镜像仓库容器与证书配置，且后端镜像仅在依赖变更时才构建传输。
   - **选项 B**：在 Tailscale 内网部署一个轻量私有镜像仓库 `registry:2`，修改两台机器 Colima 配置后通过 `docker push / pull` 按层增量传输。

3. **第二阶段切流完成后，旧后端容器何时停止回收内存**
   - **选项 A（推荐）**：**旧后端存量对话与子代理一归零即刻 `docker stop` 停止容器**（保留旧容器与代码目录不删除；若后续发现问题，`docker start` + `caddy reload` 约 15–20 秒即可恢复），优先释放 ~1 GB 内存给线上沙箱与数据库；若存量长对话持续运行，最长后台排空 30 分钟后交由新后端自动续跑并停机。
   - **选项 B**：即使旧后端已空闲，切流后仍保持热运行观察 10 分钟再 `docker stop`（10 分钟内回退仅需 3 秒，但期间多占一份后端常驻内存）。

4. **第二台 M4 Mac 的 Colima 网络配置方式**
   - **选项 A（推荐）**：在 M4 的 `~/.colima/default/colima.yaml` 配置公共 DNS 修复解析，由生产机一次性将 3 个基础镜像（`python:3.13-slim`、`node:24-alpine`、`uv`）导入 M4，日常构建直连清华 PyPI 源与国内 `npmmirror` 镜像源（若 M4 已有现成代理则同时配给 Docker 守护进程备用）。
   - **选项 B**：在 M4 上专门配置常驻网络代理，所有基础镜像与依赖均经代理从官方源拉取。

5. **第一阶段是否同步合入“镜像改为 `--only-shell` 去掉完整桌面版 Chromium”**
   - **选项 A（推荐）**：**第一阶段即在远程 M4 构建并实测 `--only-shell`**，验证爬虫第 2/3 层与图表快照通过后随第一阶段一起上线（一步省掉 ~450 MB 浏览器体积与一半浏览器下载时间，保留 `INSTALL_FULL_CHROMIUM=true` 构建参数一键回退）。
   - **选项 B**：第一阶段只清理 `uv`/`apt` 缓存（先省 ~600 MB–1 GB），`--only-shell` 放到后续单独小批验证上线。
