# Dalton 运维手册

本文提供 Dalton 生产与准生产环境的构建部署、环境变量生效规则、宿主机 `launchd` 服务运维、异地备份恢复、Tailscale Funnel 对外入口管理及常见故障处置；正文仅列环境变量名，所有容器端口统一绑定在 `127.0.0.1`。

## 1. 部署与构建（仓库现有脚本）

Dalton 用上游编排叠加 `docker-compose.dalton.yml`，配合专用后端构建和前端生产构建脚本：

### 1.1 后端重建与启动

每次改过 `src/`、`scripts/`、`plugins/`、`agent_config.dalton.yaml`、`config.dalton.yaml`、`config/dalton/` 或 `migrations/` 后，运行：

```bash
bash scripts/dalton/docker_build_backend.sh
```

- `scripts/dalton/docker_build_backend.sh` 会自动注入当前 `BUILD_GIT_SHA` 和 `BUILD_GIT_DIRTY`，保持与经典 Docker 构建器兼容（省去 BuildKit 缓存挂载，支持无 Buildx 的主机），清除宿主机代理环境变量并将六个代理构建参数（`HTTP_PROXY`、`HTTPS_PROXY`、`http_proxy`、`https_proxy`、`ALL_PROXY`、`all_proxy`）置空以直连网络构建，默认传入 `DALTON_PYPI_MIRROR=https://pypi.tuna.tsinghua.edu.cn/simple` 从清华镜像安装带 SHA-256 哈希校验的预编译 wheel（保持 `uv.lock` 原样，镜像阶段强制 `--require-hashes --only-binary :all:`，其余源码包与仓库本地可编辑包及其构建依赖交由随后的官方 PyPI `uv sync --frozen` 完成），并在 Patchright/Scrapling 浏览器下载步骤最多尝试 3 次（失败后分别等 5 秒、10 秒再试）；随后执行 `docker compose -f docker-compose.yml -f docker-compose.dalton.yml up -d --no-build backend` 启动容器，仅构建镜像时加上 `--build-only`。
- 如需切换 PyPI 源，可在调用前设置 `DALTON_PYPI_MIRROR`：例如 `DALTON_PYPI_MIRROR=https://mirrors.aliyun.com/pypi/simple bash scripts/dalton/docker_build_backend.sh` 改用阿里云镜像，或传空值 `DALTON_PYPI_MIRROR="" bash scripts/dalton/docker_build_backend.sh` 直连官方 PyPI。
- 容器启动脚本 `scripts/dalton/docker_entrypoint_dalton.sh` 会依次跑三条迁移链（上游、finance pack、Dalton）：
  1. `uv run python -m src.packs.migrate upgrade`（上游链与 finance pack 链）
  2. `uv run alembic -c src/dalton/alembic.ini upgrade head`（Dalton 链）

### 1.2 全栈与可选服务启动

```bash
# 启动基础全栈（启用 infra profile 以包含 postgres, redis，再叠加 backend, crawler, frontend, edge）
docker compose -f docker-compose.yml -f docker-compose.dalton.yml --profile infra up -d

# 启用语音转写/大文件对象存储 profile 时追加 --profile storage
docker compose -f docker-compose.yml -f docker-compose.dalton.yml --profile infra --profile storage up -d
```

- **Profile 说明**：`docker-compose.yml` 把 `postgres` 和 `redis` 放进了 `profiles: ["infra"]`。如果 `.env` 里已经设了 `COMPOSE_PROFILES=infra`，或者部署连的是外部 PostgreSQL 和 Redis，可以省掉 `--profile infra`。外部 PostgreSQL 在 `.env` 配 `DB_HOST` 就行；外部 Redis 除了改 `.env` 的 `REDIS_URL`，还得再加一个 compose 覆盖文件改写 `docker-compose.dalton.yml` 里 `backend` 写死的 `redis://…@redis:6379/0`。用本地容器库且 `.env` 没配 `COMPOSE_PROFILES=infra` 时，必须显式传 `--profile infra`，数据库和 Redis 才会跟着拉起来。
- **镜像注意事项**：`docker-compose.dalton.yml` 把 `cli` 服务放进 `profiles: ["cli-disabled"]` 让它默认关闭；`edge`（Caddy）挂载 `./web/releases:/srv-releases:ro`（站点根目录为 `/srv-releases/current`）和 `./deploy/dalton/Caddyfile`；`crawler` 跑在隔离网络 `crawl`。

### 1.3 前端生产构建

Everflow 生产 `edge`（Caddy）通过 `./web/releases:/srv-releases:ro` 与相对符号链接 `web/releases/current` 静态托管前端版本目录；日常本机手工构建默认写入 `web/dist`（独立核心安装的前端由 `deploy/standalone/Dockerfile.edge` 在镜像内构建并复制到 `/srv`，按 [STANDALONE-DEPLOY.md](./dev-guide/STANDALONE-DEPLOY.md) 通过核心 Compose 执行 `build` 再 `up -d`）。每次发布 Everflow 前端代码或调过品牌资源后，在宿主机执行生产构建并过门禁：

```bash
# Everflow Supabase 部署的常规手工构建（写入 web/dist；--require-supabase 会拒绝 local 模式）
bash scripts/dalton/build_frontend_prod.sh --require-supabase
# Everflow 生产版本目录构建并原子切换：通过持锁入口执行（共用 FD 9 部署锁）
DALTON_DEPLOY_LIB_ONLY=1 bash -c 'source scripts/dalton/ops/prod/deploy_main.sh && manual_build_frontend_release'
```

- 直接调用 `bash scripts/dalton/build_frontend_prod.sh --require-supabase --out-dir web/releases/<build-id>` 也会获取同一把部署锁（并排他 `mkdir` 占用目标目录），与自动部署和清理互斥。

- 脚本先读 `web/.env.dalton` 作为 `VITE_*` 默认值，再用仓库 `.env` 里的 `VITE_*`（以及 `DALTON_AUTH_MODE`、`SUPABASE_URL`、`SUPABASE_PUBLISHABLE_KEY` 回退）覆盖并导出环境变量，接着进 `web/` 通过单一共享入口 `pnpm build` 完成类型检查、Vite 生产打包与首屏预算校验（`web/scripts/check-critical-path.mjs`），并在 `--require-supabase` 下校验 Supabase 认证配置完整，最后构建静态帮助站点 `docs-site/`（含前端 `/help` 链接校验）并把产物复制到输出目录的 `help/` 下。传入 `--out-dir` 时通过 `DALTON_VITE_OUT_DIR` 将构建产物与帮助站写入 `web/releases/<build-id>`，原版本目录保持原样。
- 默认构建入口已经带了 `web/.env.dalton`（`VITE_BRAND_NAME=Everflow`、`VITE_BRAND_MARK=everflow`）。

### 1.4 生产部署

生产发布通过 `scripts/dalton/ops/prod/deploy_main.sh` 执行：

```bash
bash scripts/dalton/ops/prod/deploy_main.sh
# 远程构建机不可用时，显式退回生产机本机构建：
bash scripts/dalton/ops/prod/deploy_main.sh --local-build
# 变更了 docker-compose*.yml 容器配置（如 mem_limit、环境变量注入或挂载）时：
bash scripts/dalton/ops/prod/deploy_main.sh --recreate
# 研究宿主、研究数据桥、宿主任务守护进程与 AlphaEngine MCP 在相关代码有改动时自动重启；--bridge 强制全部重启：
bash scripts/dalton/ops/prod/deploy_main.sh --bridge
# 只强制重启研究宿主（com.dalton.research-host）：
bash scripts/dalton/ops/prod/deploy_main.sh --research-host
# 强制重新构建并切换渠道网关（com.dalton.channel-gateway；目录有改动时自动触发）：
bash scripts/dalton/ops/prod/deploy_main.sh --gateway
# 包含 Dalton Alembic 迁移时校对目标版本号（有待执行迁移时自动先做部署前增量物理备份）：
bash scripts/dalton/ops/prod/deploy_main.sh --expect-migration d079
# 仅在数据库三条迁移链版本可读且均已等于目标提交 head（无待执行迁移）时，复用 N 分钟内校验通过的物理备份：
bash scripts/dalton/ops/prod/deploy_main.sh --reuse-backup-minutes 60
# 如需走旧版全系统空闲等待（替代默认有界排空模式）：
bash scripts/dalton/ops/prod/deploy_main.sh --wait-full-idle
# 紧急部署：跳过「等运行中的定时任务」与「等长研究对话」两段等待：
bash scripts/dalton/ops/prod/deploy_main.sh --no-wait-long-tasks
```

- **远程构建（默认）与 `--local-build` 后备**：`deploy_main.sh` 默认在快进生产检出**之前**按锁定的 `TARGET` 调用 `scripts/dalton/ops/prod/remote_build.sh`，在远程 Apple Silicon 构建机上构建所需产物（后端镜像仅在依赖/Dockerfile/chart-render 输入变更时构建，前端与帮助站每次构建，渠道网关仅在目录变更或传 `--gateway` 时构建）。
  - **首次上线须知**：本功能合并后的**第一次部署**运行 `DALTON_LOCAL_BUILD=1 bash scripts/dalton/ops/prod/deploy_main.sh`。生产检出里当时还是旧版脚本，它不认识 `--local-build`，会忽略这个环境变量并照旧快进；快进后交接给新版脚本时，新版脚本从环境变量读到本机构建，不会在快进之后才去远程构建。首次部署完成后，之后的日常部署直接运行 `bash scripts/dalton/ops/prod/deploy_main.sh` 走默认远程构建（`DALTON_LOCAL_BUILD=1` 与 `--local-build` 等价，任何时候都可用）。
  - **前端配置转发规则**：与本地 `build_frontend_prod.sh` 一致，Vite 会把 `VITE_*` 静态内联进浏览器公开包，因此 `.env` 中全部 `VITE_*` 变量均按公开配置自动转发（请勿在 `VITE_*` 键下存放私有密钥）；非 `VITE_` 变量必须列入 `scripts/dalton/ops/prod/remote_build_vite_whitelist.txt` 显式点名才转发，其余服务端变量与密钥留在生产机。转发提取阶段禁用 dotenv 变量插值并拒绝 `${...}` / `$(...)` 变量展开，命中则在连接 SSH 前直接报错退出。
  - **后端构建开关与产物校验**：后端镜像的 `INSTALL_OBSERVABILITY` 在生产端通过 `docker compose config --format json` 按 Compose 规则解析 `backend.build.args.INSTALL_OBSERVABILITY` 后仅将最终布尔值（`true` / `false`）传给远程构建机。产物经 `zstd` 压缩与 `rsync --partial` 拉回外置盘暂存目录后，在执行 `docker load` **之前**先核对归档 SHA-256 并检查归档内 `manifest.json` 及配置对象的候选标签与镜像 ID（不一致直接拒绝加载），加载后再用 `docker image inspect` 复核镜像 ID；全部通过后才快进生产检出并在本机完成后端候选镜像 Compose 导入检查。重建 `backend` 与 `crawler` 容器的 `docker compose up` 统一附带 `--no-build`，防止镜像缺失时在生产机隐式触发本地构建。远程构建机不可达、超时或构建/校验失败时直接退出（生产检出和线上服务都不动），确认生产机内存充裕后可显式加 `--local-build` 走本机构建。
  - **环境变量配置来源（脚本不写死主机与目录）**：
    - **必填项（可在 shell 环境或仓库 `.env` 中配置，shell 优先）**：
      - `DALTON_REMOTE_BUILD_HOST`：远程构建机 SSH 目标（示例：`"everflow-builder"` 或 Tailscale SSH 主机名）
      - `DALTON_REMOTE_BUILD_DIR`：远程构建机工作目录，**必须是构建机绝对路径，不依赖 `~` 展开**（示例：`"/Users/<构建机用户>/dalton-remote-build"`，按构建机实际用户名替换）
      - `DALTON_REMOTE_STAGING_DIR`：生产机外置盘暂存目录（示例：`"/Volumes/EveSSD/Dalton/staging"`）
    - **可选项（仅从当前 shell 进程环境读取，不从 `.env` 读取）**：
      - `DALTON_REMOTE_BUILD_TIMEOUT`（远程整段超时上限，默认 `5400` 秒，独立于本地镜像构建 `DALTON_BACKEND_IMAGE_BUILD_TIMEOUT`）
      - `DALTON_REMOTE_BUILD_PLATFORM`（默认 `linux/arm64`，daemon 预检自动将 `aarch64` 归一为 `arm64`）
      - `DALTON_PYPI_MIRROR`（同 `docker_build_backend.sh`）
      - `INSTALL_FULL_CHROMIUM`（`Dockerfile.dalton` 默认 `true` 安装完整 Chromium；显式设为 `false` 时仅装 `--only-shell` 无头浏览器）
      - `DALTON_REMOTE_RSYNC_RETRIES`（默认 `3`）、`DALTON_REMOTE_SSH_CONNECT_TIMEOUT`（默认 `15` 秒）、`DALTON_REMOTE_BUILD_KEEP_STAGING`（设为 `1` 保留本机暂存归档）、`DALTON_ENV_FILE`（默认 `<repo>/.env`）、`DALTON_REMOTE_BUILD_VITE_WHITELIST`（默认 `scripts/dalton/ops/prod/remote_build_vite_whitelist.txt`）
  - **单独调用远程构建示例**（按构建机实际用户名替换 `/Users/<构建机用户>/...`）：
    ```bash
    DALTON_REMOTE_BUILD_HOST="everflow-builder" \
    DALTON_REMOTE_BUILD_DIR="/Users/<构建机用户>/dalton-remote-build" \
    DALTON_REMOTE_STAGING_DIR="/Volumes/EveSSD/Dalton/staging" \
    bash scripts/dalton/ops/prod/remote_build.sh \
      --commit HEAD --backend-tag "dalton-langalpha-backend:candidate-test"
    ```

- **发布流程**：脚本先在检出外的固定锁文件（默认 `~/Library/Logs/Dalton/deploy_main.lock`，可用 `DALTON_DEPLOY_LOCK_FILE` 覆盖）上获取排他 `flock`（并发启动的第二个部署会直接提示退出，父子接续全程共享同一把锁），核查是否存在未解决的 `deploy_pending_image.state`，再在触动任何服务、备份或 Git 前通过 Python dotenv 解析器校验生产 `.env` 语法（仅校验格式并在出错时报出行号，不执行 `source`、不打印变量值）；如传入 `--wait-full-idle` 则按旧流程调用 `wait_backend_idle.sh` 等待全系统空闲，默认发布直接继续前置准备（备份、快进、镜像构建、前端与网关构建及桥接切换均在排空**之前**完成）。随后按单次 10 秒超时（`perl` 进程超时与 PostgreSQL `statement_timeout`）读取并记录当前数据库三条 Alembic 迁移链版本（`alembic_version_dalton`、`alembic_version` 与 finance pack 的 `alembic_version_finance`；读取失败或超时时按有迁移处理并继续流程）。接着只执行一次 `git fetch origin` 并锁定目标提交 `TARGET=origin/dalton/main`，依次完成三项预检：（1）校验当前检出 `HEAD` 是 `TARGET` 的祖先（存在本地额外或分叉提交时直接报错退出）；（2）用 `git status --porcelain --untracked-files=all --ignored -- migrations/versions src/dalton/migrations/versions src/packs/finance/migrations/versions` 检查三个迁移目录保持干净（只排除 `__pycache__/` 与 `*.pyc`，存在未跟踪、被忽略、已修改或已暂存文件时列出文件并退出，先清理或提交后再部署）；（3）按 Alembic 规则（`versions` 目录下所有 `*.py`，排除 `__init__.py`）直接从 `TARGET` 的 Git 树解析 Dalton、上游与 finance pack 三条迁移链各自的唯一 head，校验每个迁移文件都显式赋值 `revision` 与 `down_revision`、全部父修订存在且从唯一 head 可遍历整条迁移链（发现缺字段、缺父修订、环或多余 head 时直接报错退出）。随后把部署前读取的数据库三链版本与 `TARGET` 的三链 head 比对：仅当传入 `--reuse-backup-minutes N`、部署前数据库三条迁移链版本均可读且**均已等于 `TARGET` 的头节点**（`no_pending_migrations`，无待执行迁移）时，脚本才会从物理备份日志中筛选 N 分钟内记录并核验物理备份链复用；只要存在待执行迁移、数据库版本不可读或无合格备份，一律调用 `scripts/dalton/ops/prod/pg_incremental_backup.sh --incremental --tag deploy` 执行一次快速的部署前增量物理备份（约十几秒，失败即发运维告警并中止部署，不回退到耗时较长的逻辑导出 `com.dalton.pg-backup`）。备份完成后记录 `PRE_FF`，快进到锁定的 `TARGET` 并断言 `HEAD` 等于 `TARGET`。
  - **快进后协议握手与新版接续**：快进完成后，脚本对比当前执行中的脚本与目标提交里的 `scripts/dalton/ops/prod/deploy_main.sh` 和 `wait_backend_idle.sh`。任一文件有更新时，将新版脚本复制到新的临时目录并依次完成三项握手校验：（1）`bash -n` 语法检查；（2）调用新版 `--resume-protocol` 核对协议版本（当前为 `2`）一致；（3）写入包含协议版本、`PRE_FF`、`TARGET`、三链版本、备份结果与网关预检状态的临时状态文件，再调用新版 `--validate-resume <state-file> -- <原参数>` 核对状态格式与原参数全部兼容。任一握手项通过后，携带成对的 `DALTON_DEPLOY_REEXECED=<TARGET>` 与 `DALTON_DEPLOY_STATE_FILE`、沿用原排他锁文件描述符启动新版脚本，从快进之后直接继续，跳过重复备份与快进；握手未通过时停止并输出手工复位指引（保留服务与前端原样，不启动新版脚本）。`DALTON_DEPLOY_REEXECED` 与 `DALTON_DEPLOY_STATE_FILE` 必须成对出现，单独传入时脚本立即拒绝运行。
  - **首次从 `web/dist` 迁移到 `web/releases/`（专用入口）**：首次上线该变更由值班人员按专用入口执行：（1）在生产检出根目录先快进到包含标准 `web/releases` 配置的目标提交（此时运行中的 `edge` 仍挂载 `web/dist`）；（2）直接执行 `bash scripts/dalton/ops/prod/deploy_main.sh --first-releases-rollout`（必要时可附 `--pre-ff <旧提交>` 指定回退基线）。部署与首次入口仅接受两种标准 bind 挂载（旧 `./web/dist:/srv:ro` 或新 `./web/releases:/srv-releases:ro`，及 `./deploy/dalton/Caddyfile:/etc/caddy/Caddyfile:ro`，短/长语法均可），遇到覆盖文件指向外部目录、`tmpfs` 或非 bind 挂载时在重建前拒绝并提示支持的配置。脚本核对运行中的 `dalton-langalpha-edge-1` 处于运行态且实际 bind 挂载本检出 `web/dist -> /srv` 后，先在重建前准备、冻结并经 `docker compose config` 与旧 `edge` 镜像 `caddy validate` 校验 `PRE_FF` 的旧 Compose 与 Caddyfile 快照，再将现有 `web/dist` 复制成 `web/releases/legacy-<UTC时间戳>-<PID>`（保留兼容旧前端 JS 的 `build` 字段并写入 `entry` 与含 `legacy-<时间>` 的 `release` 标识）、原子设置 `web/releases/current` 并校验 `index.html`、`assets/`、`help/index.html` 与 `version.json` 齐全，随后使用显式 Compose 文件与项目名重建 `edge`、校验 `/__edge_health` 专用响应（`dalton-edge-ok releases-v1`）并执行公网检查；重建开始后遇到失败或 `SIGINT`/`SIGTERM` 中断时共用同一回退流程，回退开始到旧站点 HTTP 核验结束期间延迟处理后续信号，确认旧站点 HTTP 200 正常后再放锁退出（若回退本身失败则在 FD 9 锁文件与 `.rollback-failed` 中双写故障状态、保留快照目录并输出基于冻结 `compose.args` 的人工恢复命令；全程保留 `web/dist` 原样）。若运行中的 `edge` 仍挂载旧 `web/dist` 而目标提交需要 `/srv-releases`，常规 `deploy_main.sh` 会在 `git merge --ff-only` 之前直接以退出码 `3` 退出，`HEAD`、Compose、Caddyfile 与所有服务保持原样，并提示快进后运行 `--first-releases-rollout`（仅当当前 `HEAD` 确为旧 `web/dist` 提交时附带 `--pre-ff`）。每次首次迁移尝试均使用独立回退快照目录，仅在确认无容器继续绑定旧快照后才清理；首次重建与回退的 `docker compose up` 均在独立进程组内运行并设截止时间（`DALTON_EDGE_COMPOSE_TIMEOUT`，默认 120 秒），超时或中断先终止整组再回退或记录故障。
  - **依赖变化时自动重建后端镜像**：首次上线本版脚本时，目标提交不应同时改动镜像构建输入（待新脚本先单独上线后，后续所有部署均由新版脚本在快进前落盘状态文件）。脚本在快进代码前比对 `PRE_FF..TARGET` 中 `pyproject.toml`、`uv.lock`、`scripts/dalton/Dockerfile.dalton` 及该 Dockerfile 的非业务源码构建输入（`libs/market-protocol/pyproject.toml`、`libs/chartkit/pyproject.toml`、`libs/edgar-engine/pyproject.toml`、`web/package.json`、`web/pnpm-lock.yaml`、`web/pnpm-workspace.yaml`、`web/patches/`、`web/chart-render.html`、`web/vite.chart-render.config.js`、`web/postcss.config.js`、`web/tsconfig*.json`、`web/scripts/react-plugins.ts`；常规前端业务源码改动直接沿用现有镜像）。检测到任一变化时，脚本在前端构建、数据库迁移与重启服务之前按顺序独立执行重建（约需 3–10 分钟，取决于 Docker 层缓存命中情况），且构建、导入校验、正向重建与回退重建统一使用同一套 Compose 项目名与显式 `-f docker-compose.yml -f docker-compose.dalton.yml`：
    1. **快进前写入状态文件并打回退标签**：在执行 `git merge --ff-only` 之前，脚本先把 `PRE_FF`、`TARGET`、候选标签 `dalton-langalpha-backend:candidate-<TARGET前12位>`、回退标签 `dalton-langalpha-backend:rollback-<PRE_FF前12位>` 与开始时间写入状态文件（默认 `~/Library/Logs/Dalton/deploy_pending_image.state`，可用 `DALTON_DEPLOY_PENDING_IMAGE_FILE` 覆盖），随后快进代码、记录构建前 `:latest` 的镜像 ID 并将当前 `dalton-langalpha-backend:latest` 标为回退标签 `dalton-langalpha-backend:rollback-<PRE_FF前12位>`；
    2. **构建候选镜像（45 分钟超时）**：清掉宿主机代理环境变量并传入 `DALTON_PYPI_MIRROR`（默认 `https://pypi.tuna.tsinghua.edu.cn/simple`，可按需覆写或传空值直连官方 PyPI），运行 `bash scripts/dalton/docker_build_backend.sh --build-only --tag dalton-langalpha-backend:candidate-<TARGET前12位>` 注入 `BUILD_GIT_SHA`、置空六个代理构建参数并通过镜像安装带哈希校验的预编译 wheel（源码包、本地可编辑包及构建依赖走官方 PyPI `uv sync --frozen`，浏览器下载最多尝试 3 次，间隔递增）完成直连构建，在独立进程组受 45 分钟超时保护（`DALTON_BACKEND_IMAGE_BUILD_TIMEOUT`），构建期间 `dalton-langalpha-backend:latest` 保持原样；
    3. **候选镜像导入校验（2 分钟超时，具名容器清理）**：以同一 Compose 项目、候选覆盖文件和可追踪容器名（`dalton-import-check-<PID>`）在候选镜像内执行离线导入校验（核验 `uvloop`、爬虫 `src.dalton.crawl_service` 与后端 `src.server.app` 等入口模块），在独立进程组受 2 分钟超时保护（`DALTON_BACKEND_IMAGE_IMPORT_CHECK_TIMEOUT`）；清理仅在 Docker daemon 成功响应并确认该具名容器已不存在时才算完成，无法确认时保留状态文件与容器名并以非零退出；
    4. **安全切换 `:latest`、JSON 校验 Compose 配置并重建容器**：导入校验通过后，脚本先进入 `promoting` 阶段并在状态文件记录即将切换，再在延迟信号保护段内将 `dalton-langalpha-backend:candidate-<TARGET前12位>` 标为 `dalton-langalpha-backend:latest` 并更新已换镜像标记；完整部署路径上的镜像校验与 edge 预检均通过管道直接提取所需字段、不把展开后的 Compose 配置或 `launchctl print` 整段输出存入 Shell 变量；确认 `backend` 与 `crawler` 均解析到 `dalton-langalpha-backend:latest` 后执行 `docker compose -f docker-compose.yml -f docker-compose.dalton.yml up -d --no-deps --no-build --force-recreate backend crawler`；待 `backend` 与 `crawler` 健康检查及整次部署正常完成后删除 `deploy_pending_image.state` 并确认文件已消失（删除失败时明确报告「服务已发布、状态清理未完成」并以非零退出）。
    - **失败、中断与启动拦截**：仅当构建或导入校验失败、容器清理已由 Docker daemon 确认完成、实时核对 `:latest` 仍指向构建前的镜像 ID、且数据库三条迁移链均确认仍在 `PRE_FF` 版本、容器未触动时，才恢复旧代码、删除 `deploy_pending_image.state` 并以非零退出。进入 `promoting` 阶段之后的任何错误（包括写入 `promoting` 失败、标签切换返回错误或后续阶段失败）、收到 `SIGINT`/`SIGTERM` 中断、清理无法确认、数据库迁移已推进或版本无法确认时，均保留 `deploy_pending_image.state` 并以非零退出。`deploy_main.sh` 启动时只要检测到 `deploy_pending_image.state` 存在，就会立即拒绝部署，原样打印状态文件内容与人工恢复步骤（核对 `git rev-parse HEAD`、数据库三条迁移链版本（Dalton、上游、finance，三条查询命令与两条 head 命令见 §4「恢复后核查」第 1 项）及 `:latest`/`rollback-*`/`candidate-*` 镜像指向，按实际情况恢复标签并重建 `backend` 与 `crawler`，确认健康后删除状态文件再重新部署）。容器已重建后进入回退流程时，脚本将 `dalton-langalpha-backend:rollback-<PRE_FF前12位>` 重新标为 `dalton-langalpha-backend:latest` 并以同一 Compose 配置重建 `backend` 与 `crawler` 容器；未换镜像的 `--recreate` 回退在复位到旧提交后、动容器前也会对旧提交重新执行 Compose 镜像校验。每次部署均在 `部署记录:` 中记录 `image_rebuilt`。
  - **前端版本目录构建与单步原子切换**：脚本拿快进后的 `HEAD` 三链 head 与部署前数据库版本比较得出 `MIGRATING_DEPLOY`，同步宿主机 `.venv`（`uv sync --frozen`）与前端依赖（`pnpm install --frozen-lockfile`），随后以独立进程组通过 `scripts/dalton/build_frontend_prod.sh --require-supabase --out-dir web/releases/<target短哈希>-<UTC时间戳>-<PID>`（构建前通过排他 `mkdir` 占用目标目录）将新版前端与帮助站构建到独立新版本目录，写入包含应用入口 `entry`、帮助站内容哈希 `help_hash` 与组合构建标识 `build` / `release` 的 `version.json`（从而在应用入口相同、仅帮助站变化时也会更新 `build`），记录本版自有资源清单 `.deploy-own-assets`，并从上一版本目录补拷（优先同盘硬链接）上一版自有带哈希 `assets/`、`help/_astro/` 与 Pagefind 内容寻址索引分片（`*.pf_meta`/`*.pf_index`/`*.pf_fragment`/`*.pf_filter`），确保切换瞬间仍在旧页或旧帮助页搜索的浏览器继续取得到旧资源且仅保留相邻一代。涉及渠道网关变更时同步在独立 release 目录构建网关。重启前先再次核对迁移目录与三条链 head 一致，并完成 `--bridge` / `--research-host` 与 Compose 校验，全部通过后才进入默认有界排空（传入 `--wait-full-idle` 时不走有界排空：在迁移复核之前先做全系统空闲等待，动过研究宿主或研究数据桥时在宿主服务重启后、Compose 校验前再等一次），排空结束后重建或重启 `backend`、`crawler`（以及存在配置差异或运行中容器实际挂载 `Type`/`Source`/`Destination` 与目标不一致时的 `edge`；重建 `edge` 前先核验 `web/releases/current` 存在且 `index.html`、`assets/`、`help/index.html`、`version.json` 齐全），校验后端 `/health`、Dalton 迁移版本、渠道网关切换与 `/health`、`crawler:8100/health` 及按当前生效 Caddyfile 匹配的 `edge` 就绪探测（新版要求 `GET /__edge_health` 返回 `200` 且正文为 `dalton-edge-ok releases-v1`，回退到旧 Caddyfile 时按旧文件匹配）。全部服务健康后，用临时符号链接加 `os.replace` 单步原子将相对符号链接 `web/releases/current` 指向新版本目录；随后运行 `scripts/dalton/check_public_edge.sh --expected-build <build> --expected-release <release> --dist-dir web/releases/current` 核对 HTTP 返回的 `/version.json` 与本次发布的 `build`、`help_hash`、`release` 完全一致（同时验证 Caddy 按新符号链接即时提供新版本；手工切换后亦可执行 `curl -fsS http://127.0.0.1:8088/version.json` 复核 `build` / `release` 字段），通过后在持有同一把 FD 9 部署锁的状态下清理旧版本目录（保留最近 3 个版本，始终保留当前版本与上一版本）。人工切换（`manual_switch_frontend_release`，补拷失败时中止切换）、人工构建发布（`manual_build_frontend_release`，与部署共用中断陷阱，先终止整组构建进程再清目录放锁）与自动清理（`prune_old_frontend_releases`）均复用同一把 FD 9 部署锁，从目录检查持续持锁到切换或删除结束。
- **常用参数**：
  - **后端有界排空与重启**：完成迁移目录/head 复核、`--bridge` 宿主机服务切换与 Compose 编排校验后、紧贴后端重启前，默认通过 `python -m src.server.ops.drain` 在 PostgreSQL 写入排空状态（等待截止时间 `DALTON_DRAIN_DEADLINE_MIN` 默认 `15` 分钟、轮询间隔 `DALTON_DRAIN_POLL_S` 默认 `30` 秒，并保留额外 30 分钟租约保护覆盖重启交接空档）：排空中停止领取新的定时任务、股价触发与唤醒/行情目标 outbox 通知（定时任务和已入队唤醒/行情目标通知在排空解除后继续领取，股价触发在排空结束后条件仍满足时照常触发；用户发起的新对话照常允许，已在运行的子代理继续执行，排空期间新派发或续跑的子代理由后端拒绝），所有进行中工作归零即刻继续重启，到达截止时间仍有工作时在日志中列出被中断项（类型、用户、标题、开始时间）并照常继续重启；重启前在剩余等待预算内标记 `phase='restarting'`，新后端通过 `/health` 后由部署脚本按本次 `drain_id` 经独立 Postgres 连接显式解除排空（回退、信号中断或异常退出时同样由脚本按 `drain_id` 清理；仅在租约过期或部署心跳超时后由后端启动钩子兜底清理）。传入 `--wait-full-idle` 时走原有的 `wait_backend_idle.sh` 全系统空闲等待。
  - `--wait-full-idle`：保留旧版全系统空闲等待逻辑，在开始部署前与重启后端前均调用 `wait_backend_idle.sh` 直到进行中对话与子代理全部归零。
  - `--recreate`：在 `docker-compose.yml` 或 `docker-compose.dalton.yml` 中调整了容器编排字段（如资源上限、环境变量、挂载路径）时传入，使用 `docker compose up -d --no-deps` 重建 `backend` 与 `crawler` 使配置生效；日常纯代码发布保持默认 `docker restart` 即可。每次部署开始时都会按文件名模式清理 `~/Library/Logs/Dalton/containers/<service>-<UTC时间戳>.log.gz` 中超过 14 天的旧归档；重建 `backend`、`crawler` 或 `edge` 容器前，脚本会自动将旧容器的 `docker logs --timestamps` 压缩保存至该目录（保存失败仅告警继续部署）。
  - **数据任务运行副本同步（ETF 月度资金流 / Token 用量周报 / Antigravity 系列快照）**：`scripts/dalton/data_assets/` 中的脚本与技能（含 `token_weekly_usage_tracker.py`、`cron_command_tasks.py`、`feishu_send_card.py` 等），以及 `src/dalton/llm/antigravity_series.py` 和导出的 `references/antigravity_series.json`，均由 `scripts/dalton/seed_openclaw_data.sh` 同步到运行目录（默认 `var/dalton/openclaw-data/`）。改过 `data_assets/` 或 Antigravity 模型系列配置后，需在常规 `deploy_main.sh` 之外单独执行：`bash scripts/dalton/seed_openclaw_data.sh --apply`（先可用 `--dry-run` 预览）。
  - **宿主机常驻进程自动重启**：脚本比较 `PRE_FF..HEAD` 的代码改动，研究宿主、研究数据桥、宿主任务守护进程与 AlphaEngine MCP 各自相关的代码有改动时自动重启（上次未完成的重启会在下次部署补上）；`--bridge` 与 `--research-host` 用于在代码未改动时强制重启。
  - `--no-wait-long-tasks`：跳过两段等待，用于紧急部署。默认流程在重启研究宿主或数据桥之前先等运行中的定时任务结束，在后端排空之前先等运行超过 `DALTON_DRAIN_LONG_TASK_MIN`（默认 30 分钟）且仍有活跃子代理的对话；每段按 `DALTON_DRAIN_POLL_S` 轮询，最长等 `DALTON_DRAIN_LONG_TASK_WAIT_MAX_MIN`（默认 60 分钟），到时照常继续。
  - `--bridge`：在常规完整生产发布中强制切换宿主机研究宿主（`com.dalton.research-host`，`:8951`）与研究数据桥（`com.dalton.researchdata-bridge`，`:8960`）。快进代码并完成宿主机 `.venv` 同步（`uv sync --frozen`）后，脚本按两个服务各自 LaunchAgent plist 中的解释器（附带 `-B` 跳过字节码写入）、`PYTHONPATH`、`HOME` 与 `WorkingDirectory` 解析相对路径和 `~` 路径（研究桥与部署脱敏共用 `resolve_bridge_env_file_path` 解析 `DALTON_BRIDGE_ENV_FILE`）并执行离线导入与配置自检（`--self-test`，研究宿主按生产 plist 参数一并加载 `host_connectors`；常规发布也会执行研究数据桥自检以保障后端 `/health` 依赖就绪；失败输出分别通过研究桥的 `KEY=VALUE` 解析器与研究宿主的 dotenv 加载器提取实际敏感值脱敏后再截取末 20 行）。重启阶段按「研究宿主（已加载时）→ `com.dalton.alphaengine-mcp`（已加载时）→ 研究数据桥（已加载时，未加载则提示后跳过）→ 宿主任务守护进程 `com.dalton.host-task-daemon`（`:8952`，已加载时：`--self-test`、`/admin/drain` 排空、`kickstart`、`/healthz`）→ 后端重启与健康检查」顺序执行（当同时传入 `--wait-full-idle` 时，宿主机服务就绪后额外按 `wait_backend_idle.sh` 再等一次全系统空闲；默认模式下通过有界排空协调重启）：当 `com.dalton.research-host` 已加载到 `launchd` 时，先按 plist 的工作目录、环境与归属日志确定并锁定预期 Guidepoint 归属（生产环境归属无法确认时在重启前报错退出），再以研究宿主一致的 dotenv 加载器与路径解析规则读取管理令牌并经 stdin 传入 `curl`，记录旧进程 PID 后向 `:8951/admin/drain` 发起排空并等待 `in_flight == 0`，随后执行 `launchctl kickstart -k` 并在有限预算内按截止时观测确认拿到非空且与旧值不同的新 PID（截止时查不到 PID 视为 `unknown`、仍为旧 PID 视为 `unchanged`，均不标记已替换），再等待 `:8951/healthz` 返回健康（对 `research_host_8951` 与 `legacy_proxy_8943` 两种生产归属均核对 `probes.guidepoint` 的 `target_owner`、`owner_lock_held` 与 `standby`，缺少 Guidepoint probe 视为未就绪）；在排空超时、`kickstart` 失败、PID 未变化或未知、迁移保护拦截或收到 `SIGINT`/`SIGTERM` 等任何失败或未知状态下，脚本按三态（排空中 / 已接单 / 查询未知）检查 `:8951/admin/drain`：确认排空中则发送 `drain:false` 并核验 `/healthz` 恢复接单，查询未知时限时重试，仍无法确认则在 `failed_steps` 记录 `research_host_undrain` 并给出人工恢复命令；如 `com.dalton.research-host` 处于未加载状态则打印说明并继续后续重启；若 `com.dalton.alphaengine-mcp` 已加载到 `launchd`，接着对其执行 `launchctl kickstart -k` 并做 `:8950` 健康检查（未加载时跳过）；随后重启 `com.dalton.researchdata-bridge` 并以单次 35 秒、总计 120 秒预算等待 `:8960/healthz` 返回 `ok: true` 且 `server_version` 已初始化（非 `unknown`）；宿主机服务就绪后再完成后端重启与 `:8000/health` 校验。回退路径沿用重启前锁定的预期 Guidepoint 归属，在恢复旧代码并确认旧 `.venv` 同步成功后按同样顺序重启已确认替换的宿主机研究服务，确认研究宿主 PID 已替换后再复核健康（未确认替换时记录 `research_host_revert_pid` 进 `failed_steps`）；旧 `.venv` 同步失败时跳过重启并在 `failed_steps` 与人工说明中列出已跳过服务及按序恢复步骤。
  - `--research-host`：在常规完整生产发布（含后端、前端与网关流程）中强制切换宿主机研究宿主（`com.dalton.research-host`，`:8951`，包含离线自检、锁定 Guidepoint 归属、排空、重启与健康核验；若 `com.dalton.research-host` 未加载到 `launchd` 则中止发布）；旧研究数据桥仍按常规发布执行离线自检但不重启（需要同时重启 AlphaEngine MCP 与旧桥请使用 `--bridge`）。
  - `--gateway`：强制在独立发布目录重新构建并原子切换 `com.dalton.channel-gateway`（当 `PRE_FF..TARGET` 检测到 `integrations/dalton-channel-gateway/` 有变更时会自动触发，通过 `.deploy-releases/<id>/` 与 `.deploy-current` 完成原子切换与回滚）。
  - `--expect-migration dNNN`：本次发布附带 Dalton 数据库迁移时传入，解析参数时即校验 `dNNN` 格式（无效值以状态码 `2` 退出），并在后端就绪后核对 `alembic -c src/dalton/alembic.ini current` 输出的迁移版本前缀。
  - `--reuse-backup-minutes N`（正整数分钟）：仅当部署前数据库三条迁移链版本均可读且**均已等于目标提交 `TARGET` 的头节点**（`no_pending_migrations`，无待执行迁移）时，脚本才会从备份日志筛选 N 分钟内记录并核验物理备份链（增量或全量）予以复用；遇到待执行迁移、数据库版本不可读或无合格备份时，一律调用 `pg_incremental_backup.sh --incremental --tag deploy` 执行新的增量物理备份（脚本不按备份日志里的迁移版本复用于带迁移发布；失败时告警并中止部署，不回退 `com.dalton.pg-backup`）。
- **失败回滚与迁移保护**：脚本在快进前记录 `PRE_FF`。若快进后的 `HEAD` 校验或迁移判定、`pnpm install`、前端版本目录构建、重启前二次空闲等待、容器重启/重建（`backend`、`crawler`、`edge`）、后端 `/health`、Dalton `crawler:8100/health`、`edge` 就绪探测、前端符号链接切换或 `check_public_edge.sh` 任一步失败，会调用 `revert_deploy`：
  - **前端独立回退与版本保留**：若失败发生在切换 `web/releases/current` 之前，脚本仅清理未切换的新版本目录，`current` 始终指向完整旧版本；若失败发生在切换之后（如 `check_public_edge.sh` 失败），脚本在迁移判定与 `git reset --keep` 之前先将新版自有带哈希 `assets/` 与 `help/_astro/` 补拷进旧版本目录（确保公网检查期间拿到新版 HTML 的浏览器在回退后仍可正常获取新版资源），再把 `web/releases/current` 单步原子指回上一版本目录，并保留上一版本目录（暂停自动复位代码时同时保留新旧版本目录供人工排查与切换）。收到 `SIGINT`/`SIGTERM` 时，脚本按进程组终止正在运行的构建或检查并等待整组退出后，再清理未切换的新目录并释放锁；已切换后的信号保留当前指向的完整版本与旧版本目录。
  - **自动回退代码**：同时满足本次部署无待执行迁移（`MIGRATING_DEPLOY=0`）且回退目标 `PRE_FF` 的三条迁移链 head 都等于部署前从数据库读到的版本时，按流程将代码复位到 `PRE_FF`、重新同步 `.venv` 与 `web/node_modules`（前端直接复用已保留的上一版本目录，跳过重建）。若已触动容器，同步重建/重启 `backend`、`crawler` 与 `edge`，并重跑健康检查与按旧版构建标识核对 `check_public_edge.sh`，最终以非零状态码退出。
  - **保留现场并交由人工处理**：当 `MIGRATING_DEPLOY=1`、数据库版本未能读取，或 `PRE_FF` 的三链 head 与数据库版本不一致（例如上次构建失败后本地停在含新迁移的提交、远端随后撤销该迁移）时，脚本保持当前代码与各服务现状，按实际情况说明中止原因，并打印当前与部署前的数据库三链版本以及 `PRE_FF`、`TARGET` 各自的三链 head。脚本把三条链 head 均等于当前数据库版本的提交（`PRE_FF` 或 `TARGET`）标为推荐复位目标；当两者都与数据库不一致或版本读不到时，提示先保持后端停止，给出数据库版本查询与候选提交核对命令，由值班人员先确认要部署的提交。手工处理时在部署检出根目录按输出的 1–9 步顺序执行：先只读排查（`docker ps -a`、后端日志），选择手工恢复后按第 4 节停写并暂停看门狗（`launchctl bootout` 停掉 `com.dalton.backend-watchdog`、`com.dalton.monitor-feeds`、`com.dalton.researchdata-bridge`、`com.dalton.research-host`（已加载时先经 `:8951/admin/drain` 排空）、`com.dalton.channel-gateway`，并停止 `backend`、`crawler`、`edge`）、核对 `DB_(HOST|PORT|NAME)`、执行 `bash scripts/dalton/ops/prod/pg_incremental_backup.sh --incremental --tag pre-revert` 取停写后的当前库快照（以标准输出 `ok ... verified=true` 为准并记下 `id`）并在停写状态重读三链版本（**必须同时核对上游 `alembic_version`、Dalton `alembic_version_dalton` 与 finance pack `alembic_version_finance` 的实际执行结果**；finance 表尚未建立时按未建处理）：
    - **三条路各自得到什么**：
      - 逐链降级：数据库结构回到部署前版本；保留下来的表里，部署后写入的数据仍在，降级删除的新表或新列连同其中的数据一起删除（需要的先导出）。
      - 第 4 节异地恢复：数据回到所选日期备份集的时间点，备份之后的写入随之舍弃。
      - `pg_incremental_restore.sh --target`：得到一份隔离副本，仅用于核对。
    - **降级目标一律取本次部署日志里实测的部署前版本**：日志行 `pre-deploy migrations: dalton=<版本>, upstream=<版本>, finance=<版本>` 给出三条链各自的部署前版本，下面的 `<部署前 … 版本>` 都填这一行的值（脚本输出的第 6 步已把这些值填进命令，可直接复制）。部署前版本未能读取时，按脚本输出第 5 步的提示，用部署前备份启动隔离库读出三条链版本，再定降级目标。逐个阅读沿途迁移的 `downgrade()`，需要保留的新表或新列先导出（例如审计表导出为 JSONL）。
    - **只有一条链推进且新版尚未产生业务写入**：只降这一条链，另外两条保持原样。在维护容器执行（后端保持停止）：
      - 只有 Dalton 链推进：`docker compose run --rm --no-deps --entrypoint "" backend sh -c "cd /app && uv run alembic -c src/dalton/alembic.ini downgrade <部署前 Dalton 版本>"`
      - 只有 finance 链推进：`docker compose run --rm --no-deps --entrypoint "" backend sh -c "cd /app && uv run python -m src.packs.migrate downgrade finance <部署前 finance 版本>"`（部署前 finance 表未建或为 `base` 时目标写 `base`，降到 `base` 后版本表为空属正常）
      - 只有上游链推进：`docker compose run --rm --no-deps --entrypoint "" backend sh -c "cd /app && uv run python -m src.packs.migrate downgrade base <部署前上游版本>"`
      降级后重读三条链版本，三条都等于部署前版本后再复位代码并拉起旧服务；
    - **多条链推进（包括某条链中途失败：已提交的迁移属于已发生的结构变更）**，或**新版已产生业务写入**：把每一条读数高于部署前版本的链都降回部署前版本（三条命令同上，按 Dalton → finance → 上游的顺序），降级后三条链都等于部署前版本再继续；需要保留运行期新增对话时走这条路。若决定放弃部署后的全部写入，改用部署前的增量物理备份还原点：
      1. `bash scripts/dalton/ops/prod/pg_incremental_restore.sh --target <部署前备份 ID> --backup-dir <备份根目录>`（脚本输出里已填好）。这条命令在外置盘的隔离目录合成备份并启动一个**临时隔离库容器**（名称形如 `dalton-pg-restore-<时间戳>-<随机串>`），打印主要表行数；正式库与正式后端保持原样。
      2. 隔离库只用于核验：在隔离库里核对三条链版本等于部署前版本、主要表行数合理。
      3. 要让正式库的数据回到备份点，按第 4 节「恢复步骤」做完整恢复；只需结构回到部署前版本时，用上面的逐链降级。
      4. 按脚本打印的 Cleanup 命令清理临时容器与合成目录。
      还原点之后扫码登录过的微信账号，恢复后在管理页重新扫码一次。
    - **复位代码前先设定 `RESET_SHA`，用下面两条命令打印所选提交的三条链 head（第一条输出 Dalton 与上游两条链，第二条输出 finance 链），与数据库三条链版本逐一相等后再执行 `git reset --keep "$RESET_SHA"`**：
      ```bash
      DALTON_DEPLOY_LIB_ONLY=1 RESET_SHA="$RESET_SHA" bash -c 'source scripts/dalton/ops/prod/deploy_main.sh && target_migration_heads "$RESET_SHA"'
      DALTON_DEPLOY_LIB_ONLY=1 RESET_SHA="$RESET_SHA" bash -c 'source scripts/dalton/ops/prod/deploy_main.sh && target_finance_migration_head "$RESET_SHA"'
      ```
      随后通过 `manual_switch_frontend_release` 切回对应 `web/releases/` 版本（或用 `manual_build_frontend_release` 新建版本目录并原子切换；若目标提交为旧版 `web/dist` 挂载则跑 `build_frontend_prod.sh --require-supabase`）、强制重建容器、恢复宿主机服务（含 `--bridge` 桥接；宿主任务守护进程按第 4 节卸载过时，用已安装的 plist 重新加载：`launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.dalton.host-task-daemon.plist`，再用 `curl -fsS http://127.0.0.1:8952/healthz` 确认它在运行且 `draining` 为 `false`）与健康/公网验证，全部通过后用 `launchctl bootstrap` 恢复看门狗。脚本以非零状态码退出。
  - **多账号微信迁移（`d049`）部署后外键校验**：`d049` 热表外键以 `NOT VALID` 建约束避免停机长锁；部署恢复服务后，执行 `bash scripts/dalton/ops/prod/validate_d049_fks.sh` 在独立短事务中逐条执行 `VALIDATE CONSTRAINT` 并验证 `pg_constraint.convalidated = true`。
- **边缘代理（`edge`）重载**：快进合并后通过 `deploy/dalton/Caddyfile` 差异、`docker compose config` 解析后的 `edge` 服务配置对比以及 `docker inspect` 运行中容器实际挂载比对，检测到任一变化或挂载漂移时，先确认 `web/releases/current` 存在且可服务，再在健康检查前执行 `docker compose up -d --no-deps --force-recreate edge`，随后以 60 秒统一截止时间循环探测独立于前端静态文件的 `http://127.0.0.1:8088/__edge_health`（端口由 `DALTON_EDGE_PORT` 控制，校验 HTTP `200` 与专用响应正文 `dalton-edge-ok releases-v1`）；超时直接触发回滚并以非零退出，就绪并原子切换 `web/releases/current` 后再运行 `check_public_edge.sh` 核对 HTTP `/version.json` 的 `build`、`help_hash` 与 `release` 标识。
- **启用渠道网关部署的同步发布（含研究总监归档确认卡片）**：本批归档与栅栏改动无新增数据库迁移；启用了 `channel_gateway` 能力的部署（如 Everflow）发布时，须通过 `scripts/dalton/ops/prod/deploy_main.sh` 同步更新后端、前端静态包与 `integrations/dalton-channel-gateway`（确保新增的 `archive_workspace` 仅网页确认文案与前后端快照协议一致）；后端启动钩子会在重启时自动将遗留在归档过渡态的电脑写回 `stopped`，待提供商确认终态后再清除 `config.archiving` 栅栏。独立核心安装（无渠道网关）按 [STANDALONE-DEPLOY.md](./dev-guide/STANDALONE-DEPLOY.md) 通过 `scripts/standalone/upgrade.sh` 同步更新 `backend` 与 `edge` 即可。
- **配套宿主机脚本与 `launchd` 模板**：`scripts/dalton/ops/prod/` 下同时收拢了 `wait_backend_idle.sh`、`backup.sh`、`watchdog.sh`、`colima_launch.sh` 以及 `launchd/` 下的模板（`com.dalton.backend-watchdog`、`com.dalton.colima`、`com.dalton.pg-backup`、`com.dalton.pg-basebackup`、`com.dalton.portwatch`、`com.dalton.wechat-mp-sync`、`com.dalton.wechat-mp-backfill` 各一份 `.plist.template`）。

## 2. `.env` 与叠加配置文件改动生效规则

- **`.env` 语法**：`.env` 按标准 dotenv 语法书写（支持 `KEY=value`、单/双引号、`${VAR}` 变量引用与 `#` 注释）。
- **部署级凭据与成员名册存储位置（网页设置 vs `.env`）**：
  - **部署级凭据与能力开关**：通过 **「设置 → 团队管理 → 集成凭据」** 保存的配置（公开金融与 SEC 身份、搜索引擎与 Firecrawl 密钥池、云沙箱密钥、部署品牌/时区、个人连接器能力开关、消息渠道凭据、兜底模型/向量嵌入/Whisper 转写参数）由 `src/dalton/deployment_credentials/store.py` 经 `pgcrypto` 与 `BYOK_ENCRYPTION_KEY` 对称加密写入 PostgreSQL `deployment_settings` 表，每次变更追加审计记录至 `dalton_deployment_settings_audit`（详见 [deployment-credentials.md](./features/deployment-credentials.md)）。服务器 `.env` 中已设置的同名变量优先级更高，并在网页自动显示「由服务器环境变量提供（只读）」。
  - **运行期凭据下发**：登录前公开配置（品牌名、认证方式、部署形态等）经免登录 `GET /api/v1/dalton/public-config` 下发；渠道网关启动时通过 `POST /api/v1/dalton/channels/internal/runtime-credentials` 拉取运行期凭据；核心版转写容器启动时通过 `POST /api/v1/dalton/transcriptions/internal/runtime-credentials` 拉取 Whisper 参数（修改网关或转写相关参数后需重启对应服务）。
  - **成员档位与团队凭据持有人**：统一保存在数据库 `dalton_user_roles`、`dalton_credential_holder` 与 `dalton_members` 表中，管理员在网页 **「设置 → 团队管理 → 成员与权限」** 在线调整后数秒内生效；旧环境变量 `DALTON_PM_USER_IDS` 与 `DALTON_ALLOWED_EMAILS` 已退役不再读取。
- **改完 `.env` 必须重建容器**：Docker Compose 只在创建容器时读 `.env`；修改 `INTERNAL_SERVICE_TOKEN`、`DALTON_ARTIFACT_PUBLISHING_ENABLED`、`GEMINI_API_KEY`、`XAI_API_KEY` 等 `.env` 变量后，执行 `--force-recreate` 使新变量生效：

```bash
docker compose -f docker-compose.yml -f docker-compose.dalton.yml up -d --force-recreate backend
```

  如果 `crawler` 或 `edge` 依赖的变量（比如 `INTERNAL_SERVICE_TOKEN`）也改了，对应服务也要一起 `--force-recreate`。
- **修改 `agent_config.dalton.yaml` / `config.dalton.yaml` / `src/dalton/dalton.yaml`**：虽然宿主机目录挂进了 `backend` 容器（`./agent_config.dalton.yaml`、`./config.dalton.yaml`、`./config/dalton` 等），但后端镜像启动时会核对 `/app/.build_files.sha256` 清单指纹，所以**生产改动要统一走 `scripts/dalton/docker_build_backend.sh` 重建镜像和容器**。

### 2.1 Firecrawl 多 Key 主备配置与冷却排查

- **添加第二个（及更多）Key**：在 `.env` 中按顺序配置 `FIRECRAWL_API_KEY`（主 Key），再追加 `FIRECRAWL_API_KEY_2`、`FIRECRAWL_API_KEY_3`……（从 `_2` 起按连续数字递增，遇到空缺即停止读取；只写变量名、不要把任何真实密钥写入文档或日志）。
  - 调度策略为主备切换：请求优先使用顺序最靠前且未冷却的 Key；某个 Key 返回 402 账户额度用完时标记冷却并立即用下一个可用 Key 重试同一个请求（若响应带有余额大于零，或无余额字段但文义为“本次请求所需额度不足”，多 Key 模式下直接返回提供方错误，保持其余 Key 正常）。冷却时长规则：有未来的 `resets_at` 就冷却到那时为止；`resets_at` 已过期则短冷却 5 分钟；缺少或难以解析 `resets_at` 时，若响应明确余额为 0（`<= 0`）则冷却 24 小时，若缺少余额字段则冷却 1 小时。仅当所有 Key 都处于冷却时才返回 `budget_exceeded` 并快速失败（提示最早的实际冷却截止时间 `cooldown_until`），任一 Key 冷却到期后自动恢复优先使用。
  - 改完 `.env` 后执行 `--force-recreate` 重建 `backend` 容器以重读环境变量：

```bash
docker compose -f docker-compose.yml -f docker-compose.dalton.yml up -d --no-deps --force-recreate backend
```

- **查看当前哪个 Key 在冷却**：冷却状态保存在 Redis 的 `firecrawl:key_cooldown:<fp>` 键中（`<fp>` 为对应 Key 的 SHA-256 前 12 位十六进制指纹；日志与 Redis 均不记录 Key 原文）：

```bash
# 列出当前所有处于冷却中的 Firecrawl Key 指纹
docker compose -f docker-compose.yml -f docker-compose.dalton.yml exec -T \
  -e REDISCLI_AUTH="${REDIS_PASSWORD:-redis}" redis \
  redis-cli --scan --pattern 'firecrawl:key_cooldown:*'

# 查看具体冷却记录（cooldown_until / resets_at / marked_at）与剩余冷却秒数
docker compose -f docker-compose.yml -f docker-compose.dalton.yml exec -T \
  -e REDISCLI_AUTH="${REDIS_PASSWORD:-redis}" redis \
  redis-cli GET 'firecrawl:key_cooldown:<fp>'
docker compose -f docker-compose.yml -f docker-compose.dalton.yml exec -T \
  -e REDISCLI_AUTH="${REDIS_PASSWORD:-redis}" redis \
  redis-cli TTL 'firecrawl:key_cooldown:<fp>'
```

  也可以在后端日志中检索 `Firecrawl key fp=` 对照指纹定位是哪一个 Key 触发了 402 切换或冷却；宿主机 `researchdata_bridge.py` 面向 `employee-reviews` 子进程仍仅透传单个 `FIRECRAWL_API_KEY`。

### 2.2 内置浏览器功能（默认关闭与开启条件）

- **为什么关**：合并上游 `#831` 后，Dalton 默认关闭云计算机内置浏览器功能，原因有三项：
  1. **缺少远程预览通道**：Dalton 通过单域名 Tailscale Funnel + Caddy 暴露服务，且 `DALTON-HOOK(sandbox-port-bind)` 将沙箱端口绑定到宿主机 `127.0.0.1`，需先配置独立泛解析 HTTPS 预览域（`PREVIEW_PROXY_BASE_URL`）才可向远程用户提供直播流；
  2. **网络隔离与权限边界不足**：内置出站代理 `browser_runtime/proxy.py` 未拦截私网/兄弟容器网段且会被宿主机 Fake-IP（`198.18.0.0/15`）绕过；每台计算机共用一个 Chrome 实例且 `relay.py` 无服务端控制租约校验，存在共享串屏、越权操控及权限撤回后未断开存量连接的风险；
  3. **宿主机内存与容器资源受限**：Mac Colima VM 内存余量有限、容器未配置 `/dev/shm` 扩容且缺少跨容器浏览器并发总量限制。
  - 当前通过三层总闸保持关闭：`config.dalton.yaml` 设置 `features.browser.enabled: false`（隐藏设置页开关、模型 `browser` 技能与前端 Browser 入口，使 `browser-*` 接口返回 `unavailable`），`DALTON-HOOK(browser-kill-switch)` 同步跳过沙箱侧 `browser_runtime` / `agent-browser` 包装器上传、画质同步与画质接口，且 `src/harness/core/sandbox/providers/_docker_image.py:ensure_image` 按 `is_feature_enabled_system("browser")` 决定构建参数（Everflow 的 `config.dalton.yaml` 与独立核心的 `config.core.yaml` 均将 `features.browser.enabled` 设为 `false`，因此自动传入 `INSTALL_AGENT_BROWSER=0`）。`Dockerfile.sandbox` 保持上游默认 `ARG INSTALL_AGENT_BROWSER=1`；Dalton 常规部署（`deploy_main.sh`、`docker_build_backend.sh`、`docker-compose.dalton.yml`）不重建沙箱镜像，**如后续手工重建 `langalpha-sandbox:latest` 且浏览器仍保持关闭，必须显式传入 `--build-arg INSTALL_AGENT_BROWSER=0`**（`docker build --build-arg INSTALL_AGENT_BROWSER=0 -f Dockerfile.sandbox -t langalpha-sandbox:latest .`）。现有 Playwright、Scrapling 与普通应用预览保持不受影响。
- **开之前要补哪些事**：
  1. **出站网络隔离与 Fake-IP 防护**：在实际出站连接处拦截 Mac 宿主机、Docker 网段及内网地址，并补齐 Fake-IP 真实 IP 复查；
  2. **独立授权与访问控制**：首轮试用仅限指定内部用户在个人计算机上使用；将观看与控制权限绑定到用户、计算机和连接，并在服务端校验键鼠输入的控制租约；浏览器端口改由专用接口管理，避免普通应用预览转发；
  3. **连接撤销与独立预览代理**：直播流强制走独立泛解析 HTTPS 预览代理（配好 `PREVIEW_PROXY_BASE_URL` 与边缘路由）；撤回试用权限或关闭开关时断开已建 WebSocket 并停止对应浏览器；
  4. **并发压测与资源限额**：在生产同规格隔离环境实测 Chrome（含 `/dev/shm` 评估）与分析任务并发时的内存和 CPU 占用，按实测结果限制同时运行的浏览器数量，试用先从 `light` 画质起步。
- **怎么开**：
  1. 完成上面四项前置改造并验证通过；
  2. 将 `config.dalton.yaml` 中的 `features.browser.enabled` 改为 `true`；
  3. 按第 1.1 节运行 `bash scripts/dalton/docker_build_backend.sh` 重建并重启后端；
  4. 按上游默认（`INSTALL_AGENT_BROWSER=1`）重建 `langalpha-sandbox:latest`（如 `docker build -f Dockerfile.sandbox -t langalpha-sandbox:latest .` 或显式加 `--build-arg INSTALL_AGENT_BROWSER=1`），并重建替换现有沙箱容器。

### 2.3 Drive 功能（默认关闭）与对象存储生命周期规则

- **默认关闭与启动硬门禁**：合并上游 `#872`（Drive）后，Everflow 生产（`config.dalton.yaml`）与独立核心安装（`config.core.yaml`）均默认设置 `features.drive.enabled: false`。关闭状态下，设置页实验开关、侧栏 `/drive` 入口、前端 `/drive` 路由、计算机 `.agents/drive` 挂载与智能体文件工具中的 Drive 路由均保持隐藏或关闭，后端 `/api/v1/drive/*` 与 `/api/v1/livefs/drive/*` 在入口最先校验部署级开关并统一返回 `404`。
  - 当部署同时配置了 `features.drive.enabled: true` 且 Dalton 同事访问（`colleague_sharing` / `colleague_dispatch`）或电脑 CLI 凭据（`computer_cli_tokens`）任一处于开启状态时，后端会在启动时记录明确错误日志并强制将 Drive 视为关闭（`DALTON-HOOK(drive-kill-switch)`）；已有的同事隔离防护（不挂载、`mount_guard`、挂载接口拦截）继续保留作为第二层。
- **在 Dalton 打开 Drive 前必须完成的三项前置改造**：
  1. 跨用户回合在交回会话前 `await` 卸挂载（覆盖温路径、慢路径与初始化中提前返回，确保跨用户命令开始前主机上不再挂载属主的 Drive）；
  2. `converge_soon`（及 `_load_livefs` / `_keep_drive` / `_drive_soon` 等后台收敛调用）携带真实调用者身份（`caller_user_id`），防止异步收敛任务将属主 Drive 重新挂回；
  3. 电脑 CLI 凭据（`computer_cli_tokens`）的 Drive 权限与真实调用者绑定（或在允许跨用户执行的计算机上隔离其 Drive API 权限），防止跨用户回合经公开 Drive API 读写属主 Drive。
- **对象存储分片清理与启动告警说明**：后端启动时会调用 `has_multipart_cleanup_rule(min_days=7, prefix="uploads/")` 检查主存储桶（`STORAGE_BUCKET_NAME`）是否配置了「中止未完成分片上传且 `DaysAfterInitiation >= 7`」的清理规则。
  - 当存储桶缺少该规则或天数为 6 天及以下时，后端会输出一条 `WARNING` 日志提醒运维配置，该检查仅作告警提示，正常放行启动。
  - 独立核心安装自带的 `scripts/standalone/minio_init.py` 仅负责创建私有桶并清理匿名桶策略；后续启用 Drive 前，S3 / R2 环境配置 `AbortIncompleteMultipartUpload`（`DaysAfterInitiation >= 7`），内置 MinIO 环境通过 MinIO 原生的 `stale_uploads_expiry` 配置分片清理（环境变量 `MINIO_API_STALE_UPLOADS_EXPIRY`，`docker-compose.core.yml` 默认 `24h`；启用 Drive 时设为 `168h` 及以上，因为 Drive 分片上传最长保持打开 6 天）。MinIO 经 S3 生命周期接口查不到这项设置，所以在内置 MinIO 上该启动告警每次都会出现，启动日志同时写明这两种配置方式。

## 3. 宿主机 `launchd` 服务运维

### 3.1 服务安装与常用管理命令

| 服务 Label | 安装/模板来源 | 重启命令 | 日志 / 状态位置 |
|---|---|---|---|
| `com.dalton.research-host` | `scripts/dalton/launchd/com.dalton.research-host.plist.template` | `launchctl kickstart -k gui/$(id -u)/com.dalton.research-host` | `127.0.0.1:8951`，`~/.config/dalton/research-host.env` 与研究宿主日志 |
| `com.dalton.researchdata-bridge` | `bash scripts/dalton/install_bridge.sh` | `launchctl kickstart -k gui/$(id -u)/com.dalton.researchdata-bridge` | 模板内指定宿主机 Logs（见 `install_bridge.sh`） |
| `com.dalton.transcription` | `scripts/dalton/launchd/com.dalton.transcription.plist.template` | `launchctl kickstart -k gui/$(id -u)/com.dalton.transcription` | `127.0.0.1:8965`，独立转写服务日志与 `.owner.lock`（见 `TRANSCRIPTION_SWITCH_RUNBOOK.md`） |
| `com.dalton.channel-gateway` | `scripts/dalton/launchd/com.dalton.channel-gateway.plist.template` | `launchctl kickstart -k gui/$(id -u)/com.dalton.channel-gateway` | `~/.config/dalton/channel-gateway.env` (`0600`) 与 gateway 日志 |
| `com.dalton.monitor-feeds` | `scripts/dalton/monitor_feeds/com.dalton.monitor-feeds.plist` | `launchctl kickstart -k gui/$(id -u)/com.dalton.monitor-feeds` | `var/dalton/monitor-feeds/` 状态文件与标准日志 |
| `com.dalton.ops-status-exporter` | `scripts/dalton/launchd/com.dalton.ops-status-exporter.plist.template` | `launchctl kickstart -k gui/$(id -u)/com.dalton.ops-status-exporter` | 定时导出运维任务状态 JSON 文件供后端读取 |
| `com.dalton.host-task-daemon` | `scripts/dalton/launchd/com.dalton.host-task-daemon.plist.template` | `launchctl kickstart -k gui/$(id -u)/com.dalton.host-task-daemon` | `127.0.0.1:8952`（执行宿主机数据任务）；`~/.config/dalton/host-task-daemon.env` 与 `~/Library/Logs/dalton-host-task-daemon.{log,err.log}` |
| `com.dalton.config-git-backup` | `scripts/dalton/ops/launchd/com.dalton.config-git-backup.plist.template` | `launchctl kickstart -k gui/$(id -u)/com.dalton.config-git-backup` | `~/Library/Logs/dalton-offsite-backup.log` |
| `com.dalton.db-offsite` | `scripts/dalton/ops/launchd/com.dalton.db-offsite.plist.template` | `launchctl kickstart -k gui/$(id -u)/com.dalton.db-offsite` | `~/Library/Logs/dalton-offsite-backup.log` & `*-alerts.log` |
| `com.dalton.data-backup` | `scripts/dalton/ops/launchd/com.dalton.data-backup.plist.template` | `launchctl kickstart -k gui/$(id -u)/com.dalton.data-backup` | `~/Library/Logs/dalton-offsite-backup.log` & `*-alerts.log` |
| `com.dalton.backend-watchdog` | `scripts/dalton/ops/prod/launchd/com.dalton.backend-watchdog.plist.template` | `launchctl kickstart -k gui/$(id -u)/com.dalton.backend-watchdog` | `~/Backups/dalton/watchdog.log` |
| `com.dalton.colima` | `scripts/dalton/ops/prod/launchd/com.dalton.colima.plist.template` | `launchctl kickstart -k gui/$(id -u)/com.dalton.colima` | `~/Library/Logs/dalton-colima.log` |
| `com.dalton.pg-basebackup` | `scripts/dalton/ops/prod/launchd/com.dalton.pg-basebackup.plist.template` | `launchctl kickstart -k gui/$(id -u)/com.dalton.pg-basebackup` | PostgreSQL 18 每日增量 / 每周全量物理备份日志（见 `PG_INCREMENTAL_BACKUP_RUNBOOK.md`） |
| `com.dalton.pg-backup` | `scripts/dalton/ops/prod/launchd/com.dalton.pg-backup.plist.template` | `launchctl kickstart -k gui/$(id -u)/com.dalton.pg-backup` | `~/Library/Logs/dalton-pg-backup.log` |
| `com.dalton.portwatch` | `scripts/dalton/ops/prod/launchd/com.dalton.portwatch.plist.template` | `launchctl kickstart -k gui/$(id -u)/com.dalton.portwatch` | `~/Library/Logs/dalton-portwatch/portwatch.jsonl` |
| `com.dalton.wechat-mp-sync` | `scripts/dalton/ops/prod/launchd/com.dalton.wechat-mp-sync.plist.template` | `launchctl kickstart -k gui/$(id -u)/com.dalton.wechat-mp-sync` | 公众号文章库每日两次增量同步日志 |
| `com.dalton.wechat-mp-backfill` | `scripts/dalton/ops/prod/launchd/com.dalton.wechat-mp-backfill.plist.template` | `launchctl kickstart -k gui/$(id -u)/com.dalton.wechat-mp-backfill` | 公众号文章库历史补库日志 |
| `com.dalton.alphaengine-mcp` | `scripts/dalton/launchd/com.dalton.alphaengine-mcp.plist.template` | `launchctl kickstart -k gui/$(id -u)/com.dalton.alphaengine-mcp` | `~/Library/Logs/dalton-alphaengine-mcp.{log,err.log}` |
| `com.dalton.alphaengine-desktop-watchdog` | `scripts/dalton/launchd/com.dalton.alphaengine-desktop-watchdog.plist.template` | `launchctl kickstart -k gui/$(id -u)/com.dalton.alphaengine-desktop-watchdog` | `~/Library/Logs/dalton-alphaengine-desktop-watchdog.{log,err.log}` |
| `com.dalton.guidepoint-mcp-proxy` | `scripts/dalton/launchd/com.dalton.guidepoint-mcp-proxy.plist.template` | `launchctl kickstart -k gui/$(id -u)/com.dalton.guidepoint-mcp-proxy` | `~/Library/Logs/dalton-guidepoint-mcp-proxy.{log,err.log}`（研究宿主接管后 Guidepoint 归属在 `:8951`） |
| `com.dalton.usage-collector` | `scripts/dalton/launchd/com.dalton.usage-collector.plist.template` | `launchctl kickstart -k gui/$(id -u)/com.dalton.usage-collector` | `~/Library/Logs/dalton-usage-collector.{log,err.log}` 与 `~/Library/Application Support/Everflow/usage-accounting/collector-status.json` |

查看某项服务实时状态：

```bash
launchctl print gui/$(id -u)/com.dalton.researchdata-bridge | head -n 40
```

> 安全提醒：在网页 **「设置 → 团队管理 → 集成凭据」** 修改飞书应用凭据（`DALTON_FEISHU_APP_ID` / `DALTON_FEISHU_APP_SECRET`）、Discord 机器人凭据、渠道能力开关或渠道网关运行期开关后，当网关已采用新版启动配置（`DALTON_FEISHU_CREDENTIAL_SOURCE=deployment`）时，需在确认无进行中推送后执行 `launchctl kickstart -k gui/$(id -u)/com.dalton.channel-gateway` 重启网关以拉取最新配置。
>
> 模板切换步骤：发布脚本不会自动改写现网已安装的 `~/Library/LaunchAgents/com.dalton.channel-gateway.plist`。新版模板（`scripts/dalton/launchd/com.dalton.channel-gateway.plist.template`）已改为 `DALTON_FEISHU_CREDENTIAL_SOURCE=deployment` 并移除原有的 B5 开关与 `WEB_BASE_URL`。将现有宿主机切换至新版 plist 时，请严格按以下顺序操作：
> 1. 打开现网 `~/Library/LaunchAgents/com.dalton.channel-gateway.plist` 与 `~/.config/dalton/channel-gateway.env`，在网页 **「设置 → 团队管理 → 集成凭据」** 按其中的当前值逐项填写并保存：渠道卡片里各渠道的能力开关（`DALTON_CAP_CHANNEL_FEISHU`、`DALTON_CAP_CHANNEL_DISCORD`、`DALTON_CAP_CHANNEL_WEIXIN`，各渠道由渠道能力开关直接控制）与 `WEB_BASE_URL`；卡片 D 的「研究总监向同事工作区派活开关」（对应 `DALTON_COLLEAGUE_DISPATCH_ENABLED`，旧模板为 `true`，网页默认关闭，需要明确打开）；以及从 env 文件复制的 Discord 机器人令牌（`DALTON_DISCORD_BOT_TOKEN`）。进度反馈开关（`DALTON_STATUS_FEEDBACK_ENABLED` 及三个子开关）默认已开启，保持原样即可。保存后，开关与地址的来源徽标显示「已在网页配置」，Discord 令牌显示「已设置 · 网页已保存」；
> 2. 在同一页面确认飞书应用凭据（`DALTON_FEISHU_APP_ID` / `DALTON_FEISHU_APP_SECRET`）显示「已设置 · 网页已保存」（d068 会把主管理员 Vault 中的成对凭据迁入；未显示时先在网页填写），然后只从 `~/.config/dalton/channel-gateway.env` 删除这三行明文凭据：`DALTON_FEISHU_APP_ID`、`DALTON_FEISHU_APP_SECRET`、`DALTON_DISCORD_BOT_TOKEN`，文件里的其他设置保持原样（新版 `deployment` 启动配置遇到这三项明文会拒绝启动）；
> 3. 使用 `launchctl bootout gui/$(id -u)/com.dalton.channel-gateway` 卸下旧服务，按新版模板更新 `~/Library/LaunchAgents/com.dalton.channel-gateway.plist` 后，执行 `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.dalton.channel-gateway.plist` 加载新 plist（`kickstart` 不会重新读取 plist 服务定义）；
> 4. 查看网关启动日志（`~/Library/Logs/dalton-channel-gateway.out.log` 与 `.err.log`），确认已从后端拉取运行期凭据，第 1 步中设为开启的渠道适配器都已连接，并让机器人回复一条带工作区文件的消息，核对其中的网页链接指向 `WEB_BASE_URL`。

### 3.2 研究数据常驻服务

独立研究宿主接管宿主机研究连接器后，`com.dalton.research-host`（`127.0.0.1:8951`，通过 `~/.config/dalton/research-host.env` 与 `DALTON_EXTRA_PLUGINS_DIR` 托管全部宿主机连接器及扩展插件如 `dalton-wechat-mp`）持有 Guidepoint 与 AlphaEngine 排他锁；原 `com.dalton.researchdata-bridge`（`127.0.0.1:8960`）保留 `discord-history`、通知/飞书代理、市场摘要/AI Finance 与宿主数据任务入口（切换与回滚操作详见 `scripts/dalton/ops/prod/BATCH4_CONNECTORS_SWITCH_RUNBOOK.md`、`scripts/dalton/ops/prod/RESEARCH_HOST_SWITCH_RUNBOOK.md` 及独立转写服务手册 `scripts/dalton/ops/prod/TRANSCRIPTION_SWITCH_RUNBOOK.md`）。宿主机底层数据代理服务继续保持本机回环地址：

| 服务与作用 | launchd 标签 | 端口 / 周期 | 日志与状态位置 |
|---|---|---|---|
| **AlphaEngine MCP**：运行 `server.mjs`（`/opt/homebrew/bin/node`），复用宿主机 AlphaEngine Desktop 登录态提供研报与会议纪要查询 | `com.dalton.alphaengine-mcp` | `127.0.0.1:8950`（KeepAlive） | `~/Library/Logs/dalton-alphaengine-mcp.log`、`~/Library/Logs/dalton-alphaengine-mcp.err.log` |
| **AlphaEngine 桌面端看门狗**：运行 `desktop-watchdog.sh`，检测桌面端存活与 MCP 鉴权状态；应用未启动时拉起，登录失效或模块页未打开时通过频道网关 `/internal/ops-alerts`（失败时退回 macOS 通知）提醒 | `com.dalton.alphaengine-desktop-watchdog` | 每 `120` 秒（StartInterval） | `~/Library/Logs/dalton-alphaengine-desktop-watchdog.log`、`~/Library/Logs/dalton-alphaengine-desktop-watchdog.err.log`；状态位于 `$DALTON_RESEARCH_HOME/state/alphaengine-desktop-watchdog.json` |
| **Guidepoint MCP 代理**：运行 `guidepoint_mcp_proxy.py`（`/opt/homebrew/bin/python3.12`），自动刷新短期 OAuth 访问令牌并转发 MCP 请求 | `com.dalton.guidepoint-mcp-proxy` | `127.0.0.1:8943`（KeepAlive） | `~/Library/Logs/dalton-guidepoint-mcp-proxy.log`、`~/Library/Logs/dalton-guidepoint-mcp-proxy.err.log` |

- **唯一运行模式与配置同步**：`researchdata_bridge.py`、`install_bridge.sh` 与三项宿主机常驻服务统一采用 `DALTON_RESEARCH_CODE`（代码与虚拟环境目录）+ `DALTON_RESEARCH_HOME`（运行时数据与配置目录）双目录模式；`host_services_switch.sh` 渲染 plist 时统一注入 `DALTON_RESEARCH_CODE` 与 `DALTON_RESEARCH_HOME`：
  ```bash
  # 1. 只读查看模式、服务数据路径与标签当前状态
  bash scripts/dalton/ops/host_services_switch.sh --plan

  # 2. 按顺序加载并切换到 com.dalton.* 服务并完成健康与 PID 校验
  bash scripts/dalton/ops/host_services_switch.sh --apply

  # 3. 仅重新渲染并重启已加载的 com.dalton.* 服务（适合切换目录后同步路径）
  bash scripts/dalton/ops/host_services_switch.sh --apply --rerender-only
  ```
  也可执行 `.venv/bin/python scripts/dalton/researchdata_bridge.py --check-runtime`，在输出 JSON 的 `host_services` 字段中查看 `8950`、`8943` 端口连通性与当前生效标签。

- **Guidepoint 令牌失效后重新授权**：
  ```bash
  /opt/homebrew/bin/python3.12 scripts/dalton/research_runtime/scripts/guidepoint_mcp_oauth.py
  ```
  脚本会启动 `http://localhost:8942/callback` 并打开浏览器完成 OAuth 授权，默认从环境变量或 `$DALTON_RESEARCH_HOME/config/guidepoint_mcp.env`（可用 `GUIDEPOINT_ENV_FILE` 覆盖）读取客户端凭据，授权完成后把新令牌以 `0600` 权限原子写入 `$DALTON_RESEARCH_HOME/config/guidepoint_mcp_tokens.json`（默认对应 `~/Library/Application Support/Everflow/research/config/guidepoint_mcp_tokens.json`，可用 `GUIDEPOINT_TOKENS_FILE` 覆盖）。更新令牌后执行 `launchctl kickstart -k gui/$(id -u)/com.dalton.guidepoint-mcp-proxy` 让代理立即生效。

- **AlphaEngine 删除废弃账号**：
  AlphaEngine MCP 会把在 Desktop App 中登录过的账号按 `user_id` 保存在 macOS 钥匙串（service 为 `dalton-alphaengine`），并在 `~/Library/Caches/dalton-researchdata-bridge/alphaengine_accounts_state.json`（`0600`，不含令牌）记录额度与状态元数据；过期超过 7 天后会自动停止每日登录提醒。如需彻底移除已弃用的账号：先在桌面 App 中退出该账号（否则 MCP 重启后会从 App 重新读到它的令牌），再停止 AlphaEngine MCP（运行中的进程会把内存中的账号记录写回状态文件），然后删除钥匙串条目、从状态文件 `accounts` 中移除对应 `user_id`，最后重新启动（安装时用 `DALTON_LAUNCH_AGENTS_DIR` 指定过 plist 目录的，把下面的路径换成该目录）：
  ```bash
  launchctl bootout gui/$(id -u)/com.dalton.alphaengine-mcp
  security delete-generic-password -s dalton-alphaengine -a <user_id>
  # 编辑 ~/Library/Caches/dalton-researchdata-bridge/alphaengine_accounts_state.json，删除 accounts 中的 <user_id>
  launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.dalton.alphaengine-mcp.plist
  ```

### 3.3 token 用量采集

- **作用**：`scripts/dalton/ops/usage_collector_run.sh` 选用技能自带 venv 或 `/opt/homebrew/bin/python3.12` 启动 `scripts/dalton/ops/usage_collector.py`，每 60 秒调用 Dalton 技能 `scripts/dalton/data_assets/skills/model-usage-cost` 的 `collect-broker --days 2 --json` 子命令（超时 120 秒，通过 `collector.lock` 互斥锁跳过重叠调度），把 Grok CLI 等易轮转的本地日志及时写入账本，供每周六 12:00 HKT 的宿主机数据任务 `T61`（`weekly-token-usage`）汇总。
- **标签**：`com.dalton.usage-collector`（模板位于 `scripts/dalton/launchd/com.dalton.usage-collector.plist.template`，调度参数为 `StartInterval = 60`、`Nice = 10`）。
- **指针文件与账本位置**：
  - 活跃账本指针文件位于 `~/.config/dalton/usage-state-dir`（权限 `0600`，内容为当前活跃账本目录的绝对路径）。采集器、技能 CLI 与周报脚本优先读取 `DALTON_USAGE_STATE_DIR` 环境变量或 `~/.config/dalton/usage-state-dir` 指针。
  - 当前账本默认位于 `~/Library/Application Support/Everflow/usage-accounting`（写入 plist 的 `DALTON_USAGE_STATE_DIR` 与指针文件），目录下包含：
    - `evidence.sqlite`（权限 `0600`，本地技术计量账本）
    - `collector-status.json`（权限 `0600`，原子写入 `ok`、`collected_at`、`last_ok_at`、`consecutive_failures` 等状态）
    - `collector.lock`（采集互斥锁文件）
- **排查位置**：
  - `launchd` 服务状态：`launchctl print gui/$(id -u)/com.dalton.usage-collector`
  - 当前指针指向：`cat ~/.config/dalton/usage-state-dir`
  - 采集状态文件：当前活跃账本目录下的 `collector-status.json`（查看 `ok`、`last_ok_at`、`consecutive_failures` 与 `error`）
  - 采集日志：`~/Library/Logs/dalton-usage-collector.log` 与 `~/Library/Logs/dalton-usage-collector.err.log`
  - 手动单次执行验证（显式指向临时目录，保持生产账本目录干净）：
    ```bash
    DALTON_USAGE_STATE_DIR="$(mktemp -d)" bash scripts/dalton/ops/usage_collector_run.sh
    ```

### 3.4 生产模型切换脚本（`switch_model_refs.py`）

升级默认模型后，用 `scripts/dalton/ops/switch_model_refs.py` 批量迁移 `automations.llm_model`（仅 `deleted_at IS NULL`）、`conversation_threads.llm_model` 及 `user_preferences.model_preference` 中的系统模型引用：

```bash
# 1. 必须先执行计划模式（只读，不写库；列出受影响行、指令原文片段及建议改法）
.venv/bin/python scripts/dalton/ops/switch_model_refs.py \
  --from gpt-6.1-sol-oauth --to gpt-6.2-sol-oauth \
  --from gpt-6-astra-oauth --to gpt-6.2-astra-oauth

# 2. 确认计划后加 --apply 执行；计划里含公司自动化（scope='company'）时必须传 --actor-user-id
.venv/bin/python scripts/dalton/ops/switch_model_refs.py \
  --from gpt-6.1-sol-oauth --to gpt-6.2-sol-oauth \
  --from gpt-6-astra-oauth --to gpt-6.2-astra-oauth \
  --actor-user-id <内部成员或管理员 user_id> \
  --apply
```

- **先计划后写入**：默认不加 `--apply` 为只读计划模式；写入前会校验 `scope='company'` 是否提供了合法的 `--actor-user-id`（经 `is_internal_or_admin` 校验为内部成员或管理员），缺失或无权限会在写入任何数据前报错退出。
- **归档文件位置**：执行 `--apply` 前把原始值以 `0600` 权限写入 `var/dalton/operator-records/model-switch-<UTC时间戳>.json`，并在偏好 CAS 写入完成后同步记录实际被替换的原值与跳过的冲突用户。
- **范围边界**：仅替换系统模型引用，用户自定义模型（`model_preference.custom_models`）保持原样；`automations.instruction` 文本中的旧模型名仅列出原文片段与建议改法，由人工按需修订。
- **并发与中断恢复**：线程只更新计划内的 `thread_id`（事务内核对行数不符即回滚）；用户偏好在事务内加锁重读并通过 CAS 保护，冲突时跳过该用户并报告；任一阶段失败会打印已完成与未完成进度摘要并以非零退出码退出，修复后可直接重跑（幂等，已切换行自动跳过）。

### 3.5 专项运维脚本（重复公司工作区合并）

- **历史重复公司工作区合并（`scripts/dalton/ops/merge_duplicate_company_workspace.py`）**：
  - **权限变更副作用（执行前必核对）**：执行 `--apply` 除了将重复工作区（`--dup`）的对话与知识版本合并到规范工作区（`--canon`）、标记重复项（不复制工作区磁盘文件）外，**还会把规范工作区 `canon` 的网页共享直接设为可读写（`web_access='rw'`）**，并同时写入旧的工作区级协同字段（`cos_access='rw'`）。在当前生产已开启跨人协同（`DALTON_COLLEAGUE_DISPATCH_ENABLED=true`）的环境下，研究总监协同实际权限取决于工作区所有者的账户级开关。执行前须先在预演输出中核对共享设置变更。
  - **执行与归档路径**：必传 `--dup <重复工作区UUID> --canon <规范工作区UUID>`；在宿主机直接执行时默认归档写到 `~/Backups/dalton/merge-ws-<UTC时间戳>/before.jsonl`（容器内默认 `var/dalton/operator-records/`，可用 `--archive-out` 指定路径）。在两个工作区无人使用时加 `--apply` 单事务执行并落盘 `0600` 归档，支持 `--revert <before.jsonl>` 撤销：
    ```bash
    # 1. 只读预演并核对预演中的共享设置变更
    .venv/bin/python scripts/dalton/ops/merge_duplicate_company_workspace.py \
      --dup <重复工作区UUID> --canon <规范工作区UUID>

    # 2. 确认后执行写入（按需通过 --archive-out 指定归档文件）
    .venv/bin/python scripts/dalton/ops/merge_duplicate_company_workspace.py \
      --dup <重复工作区UUID> --canon <规范工作区UUID> --apply
    ```
  - **提交后核查**：合并完成后，抽查已迁移对话链接是否正常打开，并核对规范工作区的网页共享权限及所有者的账户级研究总监协同开关是否符合预期。

### 3.6 加入或切换模型的检查清单

每次上线新模型或切换默认模型时，按以下六步逐项核验（命令中的 `<新模型key>`、`<旧模型key>`、`<提供方>`、`<管理员user_id>` 与 `<抽查用户user_id>` 按实际目标替换）：

1. **新模型配置写入 Dalton overlay，上游 manifest 保持原样**：
   对于待正式发布或待订阅开放的新模型，先在 `dalton_meta` 中添加 `"awaiting_release": true`，并把模型设为 `"visible": false`（订阅开放前选择器不显示它）；收到 T87 的 `model_released` 告警后核对实际档位，再设为可见并去掉该标记。模型定义放在出厂叠加层 `src/dalton/llm/native_overlay.json` 或团队模型目录数据库表 `dalton_team_model_catalog`，上游 `src/llms/manifest/models.json` 与 `src/llms/manifest/providers.json` 保持只读原样。核对新模型已进入叠加配置并顺利通过钩子校验：

   ```bash
   .venv/bin/python -c 'import json; d=json.load(open("src/dalton/llm/native_overlay.json", encoding="utf-8")); print("<新模型key> in overlay:", "<新模型key>" in d.get("models", {}))'
   bash scripts/dalton/check_hooks.sh --strict --audit
   ```

2. **部署后对每个订阅调用 `available-models`（`refresh=true`），确认新模型在 `ready` 中**：
   部署并重建后端后，用管理员凭据逐个刷新已连接订阅的实时列表，确认新模型落在 `ready` 列表中（当 `codex-oauth` 将新模型归入 `missing` 时，在 `.env` 中调高 `DALTON_CODEX_CLIENT_VERSION` 并用 `--force-recreate` 重建 `backend`）：

   ```bash
   for p in codex-oauth claude-oauth antigravity-oauth xai-oauth; do
     echo "=== ${p} ==="
     curl -fsS -H "X-Service-Token: ${INTERNAL_SERVICE_TOKEN}" -H "X-User-Id: <管理员user_id>" \
       "http://127.0.0.1:8000/api/v1/providers/${p}/available-models?refresh=true" \
       | python3 -c 'import json,sys; d=json.load(sys.stdin); print("status=", d.get("status"), "ready_has_target=", "<新模型key>" in (d.get("ready") or []), "missing=", d.get("missing"))'
   done
   ```

3. **确认 `/api/v1/models` 返回该模型**：
   检查公开目录接口已返回新模型元数据与可见状态：

   ```bash
   curl -fsS http://127.0.0.1:8000/api/v1/models \
     | python3 -c 'import json,sys; d=json.load(sys.stdin); k="<新模型key>"; meta=d.get("model_metadata", {}).get(k); print("in_metadata=", bool(meta), "visible=", (meta or {}).get("visible"), "provider=", (meta or {}).get("provider"))'
   ```

4. **发起一次真实模型请求**：
   通过后端探针接口向新模型发送真实 `PONG` 请求，确认返回 `"ok": true`：

   ```bash
   curl -fsS -X POST \
     -H "Content-Type: application/json" \
     -H "X-Service-Token: ${INTERNAL_SERVICE_TOKEN}" \
     -H "X-User-Id: <管理员user_id>" \
     -d '{"model_key": "<新模型key>"}' \
     "http://127.0.0.1:8000/api/v1/dalton/providers/<提供方>/probe" \
     | python3 -m json.tool
   ```

5. **需要迁移旧模型引用时，先运行计划模式，确认后再执行 `--apply`**：
   先用只读计划模式预览待更新的自动化、线程与用户偏好（含收藏和隐藏列表），确认输出后加上 `--apply`（涉及公司自动化时附带 `--actor-user-id`）：

   ```bash
   .venv/bin/python scripts/dalton/ops/switch_model_refs.py \
     --from <旧模型key> --to <新模型key>

   .venv/bin/python scripts/dalton/ops/switch_model_refs.py \
     --from <旧模型key> --to <新模型key> \
     --actor-user-id <管理员user_id> \
     --apply
   ```

6. **抽查一位用户的模型选择器可见状态**：
   用普通成员的 `user_id` 查询其可用模型接口（确认新模型落在 `ready` 中），再登录前端页面打开模型选择器确认新模型展示正常：

   ```bash
   curl -fsS -H "X-Service-Token: ${INTERNAL_SERVICE_TOKEN}" -H "X-User-Id: <抽查用户user_id>" \
     "http://127.0.0.1:8000/api/v1/providers/<提供方>/available-models" \
     | python3 -c 'import json,sys; d=json.load(sys.stdin); print("user_ready_has_target=", "<新模型key>" in (d.get("ready") or []), "status=", d.get("status"))'
   ```

## 4. 备份与恢复

完整备份配置和首次 `rclone` 授权步骤见 [scripts/dalton/ops/README.md](../../scripts/dalton/ops/README.md)；独立核心版的在线备份、恢复与升级脚本见 [STANDALONE-DEPLOY.md](./dev-guide/STANDALONE-DEPLOY.md)（`scripts/standalone/{backup,restore,upgrade}.sh`）。Everflow 生产关键规则如下：

1. **本地增量物理备份 + 三层异地容灾**：
   - `pg_incremental_backup.sh` / `com.dalton.pg-basebackup`：PostgreSQL 18 物理备份链（每周日全量 + 每日增量 + `deploy_main.sh` 部署前快速增量，详见 [pg-incremental-backup.md](./features/pg-incremental-backup.md) 与 `scripts/dalton/ops/prod/PG_INCREMENTAL_BACKUP_RUNBOOK.md`）；仅覆盖数据库本身，完整灾备恢复仍以“数据库 + 对象存储”一致性备份集与下方异地备份为准。
   - `dalton_config_git_backup.sh`：每 6 小时备份体积小、改得勤的配置（`.env` 等用 `~/.config/dalton/backup.key` AES 加密成 `.enc` 后推到私人 Git 仓库）。
   - `dalton_db_offsite.sh`：定时把最新一份已校验的备份集加密传到 Google Drive `DaltonBackup/db/<日期>/`。一份备份集包含数据库导出（`dalton-pg-*.dump`）、当天的对象清单（`minio-manifest-*.json`）、周基线之后新增对象的增量包（`minio-delta-*.tar.gz`）和已完成转写任务的归档，文件名都带运行编号。各文件先以临时名上传并校对大小和 MD5，全部通过后原子 `moveto` 改为正式名，最后发布 `LATEST.json`，记录这些文件名、校验值和对应的周基线；恢复时以这份清单为准（默认留 7 天的目录）。
   - `dalton_data_backup.sh`：每周日流式加密上传 MinIO 卷、沙箱 `/home/workspace`、Redis 快照和宿主机运行数据目录（留 4 周）。对没排除的 SQLite 文件，先在外置盘 `/Volumes/EveSSD` 上生成在线一致副本再打包，不写宿主机内置盘临时目录。
2. **密钥必须离线保管**：`~/.config/dalton/backup.key`（默认对应 `DALTON_BACKUP_KEY_FILE`，权限 `0600`）**仅保存在本地与团队密码管理器中，隔离在 GitHub 与 Google Drive 之外**。
3. **恢复步骤（按实际备份内容逐项来）**：
   - **解密参数**：`dalton_config_git_backup.sh`、`dalton_db_offsite.sh` 和 `dalton_data_backup.sh` 统一用 `openssl enc -aes-256-cbc -pbkdf2 -salt -pass "file:${DALTON_BACKUP_KEY_FILE}"` 加密。解密命令如下：
     ```bash
     openssl enc -d -aes-256-cbc -pbkdf2 -salt -pass "file:${DALTON_BACKUP_KEY_FILE}" -in <加密文件> -out <目标文件>
     ```
     也可以把远端流直接管道喂给 `openssl enc -d -aes-256-cbc -pbkdf2 -salt -pass "file:${DALTON_BACKUP_KEY_FILE}"` 解包。用 `rclone` 拉取时，建议带上 `env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY -u all_proxy -u ALL_PROXY` 绕开本地代理。
   - **恢复前先停所有写入**：
     1. 先暂停后端看门狗：`launchctl bootout gui/$(id -u)/com.dalton.backend-watchdog`（`scripts/dalton/ops/prod/watchdog.sh` 连续三次健康检查失败会重启后端，恢复期间保持停用，全部核查通过后再 `launchctl bootstrap` 加载）。
     2. 排空并停止宿主任务守护进程（它启动的任务是宿主机子进程，会继续写 `var/dalton`）：带管理令牌请求 `POST http://127.0.0.1:8952/admin/drain`（请求头 `Authorization: Bearer <DALTON_HOST_TASK_ADMIN_TOKEN>`；未设置这个变量的部署用 `DALTON_BRIDGE_ADMIN_TOKEN`），等返回 `ready_to_release_lock: true`，再 `launchctl bootout gui/$(id -u)/com.dalton.host-task-daemon`。
     3. 停掉其余会写 `var/dalton`、MinIO、Redis 和 Postgres 的宿主机 `launchd` 服务：`com.dalton.monitor-feeds`、`com.dalton.researchdata-bridge`、`com.dalton.research-host`（先经 `:8951/admin/drain` 排空）、`com.dalton.transcription`、`com.dalton.channel-gateway`，以及会冲突的备份 `launchd` 任务。
     4. 停掉应用和边缘容器：`docker compose -f docker-compose.yml -f docker-compose.dalton.yml stop backend crawler edge frontend`。宿主机如果还有跑着的沙箱容器（`${DALTON_SANDBOX_CONTAINER_PREFIX}`，默认 `langalpha-sandbox-`），先停掉里面的写入进程或容器。
     5. 停掉数据任务容器：调度器跟着后端退出只会取消协程，已经拉起的 `dalton-dt-*` 容器还会继续写 `var/dalton/openclaw-data`。执行 `docker ps --filter name=dalton-dt- -q | xargs -r docker stop` 停掉。
     6. 确认写入已停再动手恢复数据：`docker ps --filter name=dalton-dt-` 输出为空；`docker inspect -f '{{.State.Running}}' dalton-langalpha-backend-1` 输出 `false`；`launchctl list | grep com.dalton` 里上述服务都已消失；`docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -Atc "SELECT count(*) FROM pg_stat_activity WHERE datname='postgres' AND state <> 'idle' AND pid <> pg_backend_pid()"` 输出 `0`。
   - **按顺序恢复各备份项**：
     1. **密钥与配置备份（`DALTON_CONFIG_BACKUP_REPO_DIR`，默认 `~/Backups/dalton-config-repo`）**：先从密码管理器恢复 `DALTON_BACKUP_KEY_FILE`（`~/.config/dalton/backup.key`，`chmod 600`）。拉下私有配置 Git 仓库并对照 `.backup-enc-manifest.json`，用上面的 `openssl enc -d` 参数解出 `prod_overrides/`（`.env`、`agent_config.dalton*.yaml`、`config.dalton*.yaml` 等）、`dot_config_dalton/`（`~/.config/dalton/` 下的 `.env` 等配置）、`var_dalton/`（轻量配置），以及 `launch_agents/` 里的明文 `com.dalton.*.plist` 和加密的 `com.dalton.*.plist.enc`（含凭据的 plist，比如写了 `INTERNAL_SERVICE_TOKEN` 的监控面板采集服务，按 `.backup-enc-manifest.json` 解密）和 `backup_scripts/`。按目录分别放回 `DALTON_PROD_CHECKOUT_DIR`、`DALTON_USER_CONFIG_DIR`、`DALTON_PROD_VAR_DIR` 和 `DALTON_LAUNCHAGENTS_DIR`，敏感 `.env` 和 plist 保持 `0600`。
     2. **按同一份清单取数据库、对象清单、对象增量与周基线**：每天的异地备份在 `gdrive:DaltonBackup/db/<YYYY-MM-DD>/LATEST.json` 记录当天的备份集。先读这份清单（`rclone cat gdrive:DaltonBackup/db/<YYYY-MM-DD>/LATEST.json`），按其中的字段取文件，文件名都带运行编号，以清单为准：
        - `artifacts.dump.filename`：数据库导出（`dalton-pg-*.dump.<运行编号>.enc`）；
        - `artifacts.minio_manifest.filename`：当天的对象清单（`minio-manifest-<备份集编号>.json.<运行编号>.enc`），列出数据库快照引用的每个对象（桶、键、`archived_sha256`）；
        - `artifacts.minio_delta.filename`：对象增量包（`minio-delta-<运行编号>.tar.gz.enc`），内含周基线之后新增的对象，按 `objects/<sha 前两位>/<sha>` 存放；
        - `artifacts.asr_jobs.filename`（有转写任务时）：已完成转写任务的目录归档；
        - `baseline_id`、`baseline_dir`、`baseline_manifest_path`：对应的周基线，位于 `gdrive:DaltonBackup/weekly/<baseline_dir>/`。先取 `weekly/<baseline_dir>/baseline-<baseline_id>.json`，再按它的 `artifacts.minio.filename` 取周基线包（`minio-<日期>-<运行编号>.tar.gz.enc`）。
        每个文件下载后对照清单里的大小与 MD5，再用上面的 `openssl enc -d` 解密。把解密后的对象清单路径记进变量，后面的命令直接用：`MINIO_MANIFEST="$(ls -t "$PWD"/minio-manifest-*.json | head -1)"`（在存放解密文件的目录执行，执行后 `echo "$MINIO_MANIFEST"` 确认是当天的清单）。
     3. **PostgreSQL**：先只启动 `postgres`（`docker compose -f docker-compose.yml -f docker-compose.dalton.yml --profile infra up -d postgres`），把解密后的 `.dump` 用 `pg_restore --clean --if-exists --exit-on-error` 灌进目标库；随后在维护容器里把三条迁移链升到 head（`uv run python -m src.packs.migrate upgrade`，再 `uv run alembic -c src/dalton/alembic.ini upgrade head`）。在启动 `backend`、`research-host` 与任何定时调度前，对恢复库执行共用前置清空脚本 `psql ... -v ON_ERROR_STOP=1 < scripts/dalton/sql/personal_integrations_restore_reset.sql`（将存量个人连接令牌清空并置为 `needs_reauth`，同时清空待吊销令牌与 OAuth 暂存状态）。
     4. **MinIO 对象存储（周基线 + 对象增量，按当天清单写入）**：启动空的 `minio`（`--profile storage up -d minio`）。解开周基线包与对象增量包，两者合起来是一个按 `archived_sha256` 取对象的池；按当天对象清单逐条把对象写入清单指定的桶和键（清单里没有的旧键留在包里，不写入）。写完后列出桶内全部键，与当天清单的键集合完全相等。
     5. **Redis 快照（`gdrive:DaltonBackup/weekly/<baseline_dir>/` 下由 `baseline-<baseline_id>.json` 的 `artifacts.redis.filename` 指定）**：确认 `DALTON_REDIS_CONTAINER`（默认 `dalton-langalpha-redis-1`）处于停止状态。解密拿到 RDB 文件，写回 `langalpha-redis-data` 卷的 `/data/dump.rdb`（开了 AOF 的话先清掉同目录下残留的 `appendonlydir`，免得盖过 RDB 加载），再启动 `redis` 并核对 `REDIS_PASSWORD` 和 `.env` 一致。
     6. **宿主机 `var/dalton`（同一周目录下由 `artifacts.var_dalton.filename` 指定）**：清空或移走旧的 `DALTON_PROD_VAR_DIR`（默认 `var/dalton`），解密后用 `tar xzf - -C <PROD_VAR_DIR>` 解压恢复。这个包里已经通过 `backup_lib.py:snapshot-sqlite` 合入了在线一致的 SQLite 副本，并排除了 `-wal`/`-shm`/`-journal` 以及 `DALTON_DATA_VAR_EXCLUDES` 里可重建的目录。如果里面有 `DuckDB` 或 `neo4j`，它们的一致性依赖备份窗口期间没有写入。
     7. **转写任务归档（当天清单的 `artifacts.asr_jobs.filename`）**：在 `var/dalton` 周包恢复之后做，日归档比周包新。设定转写任务目录 `ASR_JOBS_DIR="${DALTON_ASR_JOBS_DIR:-$PWD/var/dalton/asr_jobs}"`（在仓库根目录执行；转写服务在 LaunchAgent 里另设了 `DALTON_ASR_JOBS_DIR` 时，先用 `plutil -extract EnvironmentVariables.DALTON_ASR_JOBS_DIR raw ~/Library/LaunchAgents/com.dalton.transcription.plist` 读出并导出这个变量），把解密后的归档解压到这个目录。
     8. **收敛在途任务并核对引用**（在仓库根目录，数据库、MinIO、`var/dalton` 与转写归档都已恢复后）：
        ```bash
        # 把快照时未完成的上传与转写任务收敛到终态
        .venv/bin/python scripts/dalton/ops/backup_lib.py reconcile-restored-inflight-states --asr-jobs-dir "$ASR_JOBS_DIR"
        # 核对数据库里的每条文件引用都在当天对象清单里，且目标桶里有对应的键、大小一致；已完成的转写任务在转写目录里有对应文件
        .venv/bin/python scripts/dalton/ops/backup_lib.py verify-restored-refs --manifest "$MINIO_MANIFEST" --asr-dir "$ASR_JOBS_DIR"
        ```
        两条命令都以退出码 0 为通过。
     9. **沙箱工作区（`gdrive:DaltonBackup/weekly/<baseline_dir>/sandbox-<容器名>-<YYYY-MM-DD>-<运行编号>.tar.gz.enc`，运行编号是周清单里的 `run_id`）**：如果目标 `langalpha-sandbox-*` 容器还在宿主机上且需要还原 `/home/workspace`，可以把对应 `.tar.gz.enc` 解密后在容器停机或无写入时 `docker cp` 解压回 `/home/workspace`。超过 `DALTON_SANDBOX_MAX_SIZE_GB`（默认 `5` GiB）的沙箱在备份时会被跳过；常规工作区和聊天附件也能靠恢复好的 Postgres 和 MinIO 重放冷重建。
     10. **拉起应用与宿主机服务**：依次启动 `backend`、`crawler`、`edge`（`docker_entrypoint_dalton.sh` 启动时会把三条迁移链升到 head），再重新加载停写时停掉的宿主机 `launchd` 服务（宿主任务守护进程、研究宿主、转写服务、数据桥、渠道网关、看板采集），恢复后核查全部通过后最后加载 `com.dalton.backend-watchdog`。
   - **恢复后核查**：
     1. 三条迁移链版本校验（Dalton、上游、finance）：数据库里的三个版本与当前检出 `HEAD` 的三条链 head 逐一相等。
     ```bash
     # 数据库里三条链的当前版本（finance 表尚未建立时查询会报表不存在，按「未建」处理）
     docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -Atc "SELECT version_num FROM alembic_version_dalton"
     docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -Atc "SELECT version_num FROM alembic_version"
     docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -Atc "SELECT version_num FROM alembic_version_finance"
     # 某个提交的三条链 head：第一条命令输出 Dalton 与上游，第二条输出 finance
     DALTON_DEPLOY_LIB_ONLY=1 bash -c 'source scripts/dalton/ops/prod/deploy_main.sh && target_migration_heads HEAD'
     DALTON_DEPLOY_LIB_ONLY=1 bash -c 'source scripts/dalton/ops/prod/deploy_main.sh && target_finance_migration_head HEAD'
     ```

     2. 健康与端到端检查：依次跑 `GET /health`、带认证的 `GET /api/v1/dalton/openclaw/health`、`bash scripts/dalton/check_bridge.sh`、`bash scripts/dalton/check_public_edge.sh`。
     3. 持久数据校验：对 `var/dalton` 下的关键 SQLite 库跑 `sqlite3 <数据库路径> "PRAGMA integrity_check;"`，再去 MinIO 或应用里抽查近期音频转写和工作区聊天附件是否正常打开。
   - **SQLite `-wal` 告警处置**：碰上 SQLite `-wal` 残留且目录不可写导致备份脚本告警时，先确认没有进程在写，再跑一次 `sqlite3 <数据库路径> "PRAGMA wal_checkpoint(TRUNCATE);"`。

### 4.1 冷冻备份集加密上传（`upload_frozen_backup_set.sh`）

使用 `scripts/dalton/ops/prod/backup.sh --tag manual-pre-blob-inline` 生成本机冷冻备份集后，可通过 `scripts/dalton/ops/prod/upload_frozen_backup_set.sh` 将整套文件（数据库 `.dump`、`asr-jobs` 归档包、`backup-set` 与 `minio-manifest` 两份清单，以及对应对象归档）加密同步到 `<DALTON_RCLONE_REMOTE>:<DALTON_RCLONE_DRIVE_DIR>/frozen/<tag>-<备份集ID>/`（例如 `gdrive:DaltonBackup/frozen/manual-pre-blob-inline-<set>/`）：

```bash
# 1. 预演模式（默认）：校验备份集并列出待上传文件、大小与远端目标路径
bash scripts/dalton/ops/prod/upload_frozen_backup_set.sh <备份集ID>

# 2. 实际执行：核对明文 SHA-256、流式加密上传、复核暂存与最终路径大小及 MD5，并加密写入 MANIFEST.json.enc，清理临时目录后输出 ok
bash scripts/dalton/ops/prod/upload_frozen_backup_set.sh <备份集ID> --apply
```

- **配置、密钥与空间预检**：脚本读取 `~/.config/dalton/offsite-backup.env`，沿用既有 `DALTON_BACKUP_KEY_FILE`（需已存在且可读）、`openssl enc -aes-256-cbc -pbkdf2 -salt`、`DALTON_RCLONE_REMOTE`、`DALTON_RCLONE_DRIVE_DIR` 以及外置盘缓存、临时与日志目录；全部 `rclone` 调用自动绕开本地代理。打包对象归档前会检查外置盘可用空间达到待打包对象体积的 1.1 倍以上，并核对 Google Drive 剩余空间达到待传密文体积的 2 倍以上。
- **端到端校验与加密续传**：上传前及流式加密过程中逐项核对源文件 SHA-256 与对象归档成员完整性；`moveto` 转正后对最终远端路径复核大小与 MD5，并将含当前密钥指纹的续传清单加密保存为 `MANIFEST.json.enc`。重复执行同一备份集时，脚本先在受限临时目录解密并验证 `MANIFEST.json.enc` 与当前密钥一致，再跳过已通过校验的文件；所有临时文件确认清理完毕后输出 `ok`，日志仅记录文件名、字节大小与执行结果。同一目标同时只能运行一次；缺可信摘要的旧备份集需先补校验（预演模式会列出计划并标明“缺可信摘要”）。

## 5. 公开入口与网络边界

Dalton 宿主机对外服务**严格只通过 Tailscale Funnel `:8443` -> Caddy `edge`（`127.0.0.1:8088`）** 暴露（细节见 [dev-guide/PUBLIC-DEPLOY.md](./dev-guide/PUBLIC-DEPLOY.md)）：

- **严禁关闭 Tailscale Funnel `:8443 -> 127.0.0.1:8088` 映射**：这是 Dalton 唯一的对外入口；同时严禁改动宿主机上原有的 `:443` 或 `:10000` 等既有服务映射。
- **校验公网入口健康**：

```bash
bash scripts/dalton/check_public_edge.sh
# 需要测试 WebSocket 鉴权通道时传入有效用户 JWT：
# DALTON_WS_TEST_TOKEN="<jwt>" bash scripts/dalton/check_public_edge.sh
```

- 每次重打前端构建或重启 `edge` 容器后跑一次 `check_public_edge.sh`，确认只放行回环和 Caddy 反代路径，`/`、`/version.json`、`/assets/` 和 `/ws/v1/market-data/status` 正常返回，`/health`、`/docs`、`/openapi.json` 等边缘屏蔽路径返回 `404`，未鉴权或伪造服务头的 `/api/v1/users/me` 返回 `401`。

## 6. 健康检查清单

```bash
# 1. 后端健康与部署指纹检查（后者需 CurrentUserId 鉴权，可用 Bearer JWT 或 X-Service-Token + X-User-Id）
curl -fsS http://127.0.0.1:8000/health
curl -fsS -H "X-Service-Token: ${INTERNAL_SERVICE_TOKEN}" -H "X-User-Id: <user_id>" \
  http://127.0.0.1:8000/api/v1/dalton/openclaw/health

# 2. 宿主机 researchdata 桥接与声明来源校验
bash scripts/dalton/check_bridge.sh

# 3. 公网入口与 Caddy 静态托管校验
bash scripts/dalton/check_public_edge.sh

# 4. AlphaEngine 搜索缓存命中与额度日报
python3 scripts/dalton/alphaengine_usage_report.py
```

## 7. 常见故障与处理

| 现象 | 常见原因 | 处理方法 |
|---|---|---|
| 改了 `.env` 后后端行为没变 / 新变量没生效 | 只跑了 `restart`，没重建容器 | 跑 `docker compose -f docker-compose.yml -f docker-compose.dalton.yml up -d --force-recreate backend` |
| `/api/v1/dalton/openclaw/health` 报镜像或清单漂移 | 容器里的代码或配置和镜像构建指纹对不上 | 跑 `bash scripts/dalton/docker_build_backend.sh` 重新打包构建 |
| 前端打开空白页、旧 UI 或登录报错 | 没重跑生产构建，或漏加 `--require-supabase` | Everflow 生产经持锁入口执行 `manual_build_frontend_release` 更新 `web/releases/current`（常规手工构建跑 `bash scripts/dalton/build_frontend_prod.sh --require-supabase`），再查符号链接、`edge` 状态与 `/version.json` |
| 飞书文档授权或通知报 401 / 启动退出 | 集成凭据缺失，或修改后尚未重启网关 | 在「设置 → 团队管理 → 集成凭据」确认 `DALTON_FEISHU_APP_ID` / `DALTON_FEISHU_APP_SECRET` 已保存，然后重启 `com.dalton.channel-gateway` |
| A 股盘中监测分时或 ETF 板块偶发延迟 / 502 | 东方财富全市场扫描触发上游 IP 限流 | 确认在用限流后的默认参数（`ETF_SCAN_TTL_TRADING=120`）并关掉残留旧脚本，再查 `com.dalton.monitor-feeds` 状态 |
| 语音转写或大文件上传报存储未配置 | 起 Compose 时漏了 `--profile storage`（或 `--profile infra`），或者 MinIO 没初始化 | 用 `--profile infra --profile storage up -d`（用外部 DB/Redis 时 `--profile storage up -d minio`）拉起 `minio`，并对照 `AUDIO-STORAGE.md` 查 `DALTON_ASR_STORAGE_*` 变量 |
| 外置盘没挂载导致夜间备份失败 | `/Volumes/EveSSD` 掉线，脚本按规定拒绝退回内置盘 | 挂回外置盘后手动补跑 `bash scripts/dalton/ops/dalton_db_offsite.sh` |
| 监控面板点“发布/更新”返回 403 `artifact_publishing_disabled` | 当前环境没开发布总开关 | 检查 `.env` 里的 `DALTON_ARTIFACT_PUBLISHING_ENABLED=true` 并重建 `backend`（见 [monitors.md](./features/monitors.md)） |
| 覆盖单元绑定/解绑/归档返回 409 | 单元已绑定其他工作区，或当前绑定工作区仍有活动受管任务/未开始执行 | 切换工作区须先解绑再重新绑定；解绑或归档前须先关闭跟踪（会暂停相关标准与财报任务并跳过未开始执行），再执行解绑或归档 |

### 覆盖单元（绑定 / 解绑 / 归档规则）

- 同事自己创建的同名或同代码任务属于他们的个人任务，不挡住解绑或归档。
- 解绑或归档后，原工作区里剩下的任务按普通个人任务处理。

## 8. 财报日历切换到 Google 官方接口

本节用于 Everflow 生产环境将 `richard-earnings` 财报日历周扫从宿主机 `gws`（`DALTON_GCAL_BACKEND=legacy_gws`）切换到 Google 官方 Calendar MCP（`DALTON_GCAL_BACKEND=official_mcp`）。逐步照做的清单（预演、确认周扫结案、切流、撤权两条路径、按授权代次清理旧日程、回退）见 [EARNINGS_CALENDAR_CUTOVER_RUNBOOK.md](../../scripts/dalton/ops/prod/EARNINGS_CALENDAR_CUTOVER_RUNBOOK.md)。关键时间节点：

| 日期 | 里程碑与决策条件 |
|---|---|
| **2027-01-08（最晚）** | 探针①最晚决策日。全项通过则推进 `official_mcp` 切流；任一项受阻（如无人值守写操作触发 `elicitation_required`）则立即启动预案 A 开发与验证。 |
| **2027-01-15（最晚）** | 常规 `official_mcp`（或预案 A 首选 `official_gwscli`）最晚切流日。 |
| **2027-01-24（最晚）** | 预案 A 触发后 `legacy_gws` 最长保留截止日；兜底飞书专用财报子日历须于该日前完成切换。 |
| **2027-01-31（最晚）** | 财报 `legacy_gws` 分支停用截止日（Google 直连 REST 自 **2027-02-01** 起受限）。 |

### 8.1 前置检查

1. **Google Cloud 项目与 OAuth 客户端**：
   - 在项目 `dalton-workspace` 中确认已启用 `Google Calendar API` 与 `Google Calendar MCP API`（`calendarmcp.googleapis.com`），项目保持免费标准档（Standard Tier），同意屏幕为外部正式发布态（`External` + `In production`）。
   - 确认 Web OAuth 客户端已勾选 `is_agentic`（AI 智能体客户端），已获授权的重定向 URI 包含 `https://<部署域名>/api/v1/dalton/integrations/google/callback`。
2. **部署凭据与环境变量**：
   - 确认「设置 → 团队管理 → 集成凭据」或 `.env` 中已就绪 Google OAuth `Client ID` / `Client Secret`，并核对以下变量已配置正确：
     - 后端 `.env`：`DALTON_TRACKER_CALENDAR_OWNER_ID`、`DALTON_TRACKER_CALENDAR_AUTOMATION_ID`、`DALTON_GCAL_CALENDAR_ID`、`DALTON_BRIDGE_URL`、`DALTON_BRIDGE_ADMIN_TOKEN`、`DALTON_GCAL_BACKEND=legacy_gws`（§8.1–§8.2 切流前保持 `legacy_gws`，至 §8.3 第 3 步统一切换）。
     - 宿主机 `~/.config/dalton/researchdata-bridge.env`：`DALTON_GCAL_CALENDAR_ID`、`DALTON_BACKEND_INTERNAL_URL`、`DALTON_BRIDGE_ADMIN_TOKEN`、`DALTON_GCAL_BACKEND=legacy_gws`（§8.1–§8.2 切流前保持 `legacy_gws`，至 §8.3 第 3 步统一切换）。
3. **属主增量写权限授权与目标子日历绑定**：
   - 财报日历属主（`DALTON_TRACKER_CALENDAR_OWNER_ID` 对应成员）登录生产站点，进入「设置 → 个人设置 → 消息与渠道 → 个人日历与邮箱连接（Google 日历）」。
   - 首次连接时勾选 **「额外授予财报日历写入权限」** 后点击 **「连接」**；若已处于只读连接状态，点击 **「额外授予财报日历写入权限」** 完成增量授权。授权成功后状态栏显示 **「已授财报写入权限」**。
   - **绑定专用财报子日历（两种方式任选其一）**：
     - **方式一（推荐，网页设置页）**：在「设置 → 个人设置 → 消息与渠道 → 个人日历与邮箱连接（Google 日历）」连接行的 **「专用财报子日历 ID」** 输入框中填入与生产 `DALTON_GCAL_CALENDAR_ID` 一致的子日历 ID，点击 **「保存子日历」**。
     - **方式二（属主已认证会话 API）**：通过无回显输入读取属主会话令牌并经标准输入 `curl -K -` 传递，避免写入临时文件或进入终端历史：

     ```bash
     # 先加载部署 .env 获取目标子日历 ID
     set -a && source .env && set +a
     # 无回显读取属主会话令牌并经 curl -K - 传递，随后清理变量
     printf '请输入属主会话令牌（输入过程隐藏）：'
     IFS= read -r -s OWNER_JWT && printf '\n'
     printf 'header = "Authorization: Bearer %s"\n' "${OWNER_JWT}" \
       | curl -fsS -K - -X PATCH \
           -H "Content-Type: application/json" \
           "http://127.0.0.1:8000/api/v1/dalton/integrations/google/calendar" \
           -d "{\"tracker_calendar_id\":\"${DALTON_GCAL_CALENDAR_ID}\"}"
     unset OWNER_JWT
     ```

### 8.2 执行探针①

所有宿主机探针命令先加载对应环境的 `.env`（确保 `DALTON_TRACKER_CALENDAR_OWNER_ID`、`DALTON_TRACKER_CALENDAR_AUTOMATION_ID`、`DALTON_BRIDGE_URL`、`DALTON_BRIDGE_ADMIN_TOKEN` 等变量在 Python 读取 CLI 默认值前就绪）。本节在生产保持 `DALTON_GCAL_BACKEND=legacy_gws` 的前提下完成切流前验收：阶段 A 与阶段 B3 在隔离测试栈（配置为 `official_mcp`）验证断开清理闭环与官方通道全链路技能调用，阶段 B1 与阶段 B2 直接核验生产财报子日历的官方 MCP 读写能力。本节全部子项通过且命令退出码为 `0` 后进入 §8.3 切流；生产环境的 B3 通道核验在切换后按 `scripts/dalton/ops/prod/EARNINGS_CALENDAR_CUTOVER_RUNBOOK.md` §3 第 3、4 步执行，恢复周扫后按同一手册 §3 第 5 步核对第一次周六正常运行。

1. **阶段 A（隔离测试栈断开与人工清理演练）**：
   - 阶段 A 由运维负责人（lead）在本机独立隔离测试栈上使用专用测试 Google 账号与专用测试子日历人工执行；个人连接令牌与受影响对话记录清除逻辑的自动化回归由单元测试与真实 PostgreSQL 集成测试（`tests/integration/dalton/test_user_integrations_purge_db.py`）覆盖。
   - **步骤 A1——准备前置条件与隔离核对**：
     1. 启动独立隔离测试栈，确认其数据库为隔离测试库（库名以 `_test` 结尾或独立测试实例，与生产库、生产属主 Google `sub` 及生产 `DALTON_GCAL_CALENDAR_ID` 均完全分离）。
     2. 在隔离测试栈配置专用测试属主账号 `DALTON_TRACKER_CALENDAR_OWNER_ID` 与专用测试子日历 `DALTON_GCAL_CALENDAR_ID`，登录隔离栈网页「设置 → 个人设置 → 消息与渠道 → 个人日历与邮箱连接（Google 日历）」用专用测试 Google 账号授予财报写入权限并绑定该测试子日历。
     3. 准备演练样本：在测试私密线程中触发至少 1 轮个人日历调用；在测试子日历中创建至少 1 条带 Dalton 财报标记（`Created by Dalton earnings tracker`）的受管测试日程与 1 条普通个人日程；在测试财报工作区确认 `state/richard-earnings/watchlist.json`（含 `calendar_event_id` 与 `pending_delete_event_ids`）及 `state/richard-earnings/scans/<日期>/apply.json`（含 `event_id` 与 `old_event_id`）均已落盘。
     - **判定标准**：上述测试库、测试账号、测试子日历与生产完全隔离，私密线程、工作区文件与测试子日历样本均准备齐全。
   - **步骤 A2——区分断开/确认撤权与 `needs_reauth`，核验个人令牌清除与待清理记录**：
     1. **路径一（已在 Dalton 断开或收到官方确认撤权）**：在隔离测试栈网页「设置 → 个人设置 → 消息与渠道 → 个人日历与邮箱连接（Google 日历）」点击 **「断开」**（或收到官方确认的用户撤权事件），先在 `dalton_integration_purge_ledger` 登记清理账本（含断开时连接绑定的 `tracker_calendar_id`）并锁定受影响线程，随后清除个人连接令牌与受影响对话记录，待本地清理完成更新为 `local_purge_status = 'completed'` 时写入 `tracker_reconcile_needed = TRUE`（验收须等待 `local_purge_status = 'completed'`）。
     2. **路径二（仅在 Google 第三方应用权限页撤权，后续刷新返回 `invalid_grant`）**：该路径下令牌刷新收到 `invalid_grant` 时，系统清除令牌并将连接置为 `needs_reauth`（提示重新连接并暂保留对话，此时尚未进入断开清理流程）。验收待清理记录前，先在隔离测试栈 Dalton 网页「设置 → 个人设置 → 消息与渠道 → 个人日历与邮箱连接（Google 日历）」对该 `needs_reauth` 连接点击 **「断开」** 完成显式断开，再进入下方清除与账本核查。
     3. 断开执行期间验证门禁：向受影响私密线程发送消息、启动运行或发起分支复制（Fork），均返回 `409 personal_data_purge_in_progress`。
     4. 待断开完成后，逐项核查结果：
        - **个人连接令牌与对话存储**：`dalton_user_integrations` 中该连接行已清除；检查点与压缩摘要三处副本（摘要消息正文、`response_metadata.context_summary.summary_text`、`ui` 记录 `metadata.replaced_summary.summary_text`）、`conversation_queries`、`conversation_responses`（含 `steering_inputs` 与 `replay_facts`）、`turn_slices`、`provenance_records`、`hook_outbox`、Redis 对应 `run_id` 事件流键、`thread_transcripts` / `thread_transcript_files`、`thread_search_turns`、`dalton_integration_action_approvals` 均已按清除规范清理完毕。
        - **待清理记录与保留现场**：`dalton_integration_purge_ledger` 中对应记录满足 `local_purge_status = 'completed'`、`tracker_reconcile_needed = TRUE` 且 `purged_max_turn_by_thread->'_tracker_context'->>'tracker_calendar_id'` 与断开前测试连接绑定的子日历 ID 一致；测试子日历上的日程与工作区 `watchlist.json` / `apply.json` 保持原样等待人工核对。
     - **判定标准**：个人连接令牌与受影响对话存储清理完毕、线程解封后可正常发送新轮次并搜索命中新内容、账本准确生成一条含历史 `tracker_calendar_id` 的 `tracker_reconcile_needed = TRUE` 待清理记录，且测试子日历日程与工作区文件均保持完好。
   - **步骤 A3——演练人工清理并结案**：
     1. 先暂停并排空测试栈周扫。隔离测试子日历只存放演练样本，测试日程按写入标记直接清理（不走生产的候选规则）：在 Google 日历网页上打开专用测试子日历，删除描述含 `Created by Dalton earnings tracker` 的受管测试日程，保留普通个人测试日程；从测试工作区的 watchlist.json 与 apply.json 中移除这些事件 ID；再用 `scripts/dalton/ops/prod/EARNINGS_CALENDAR_CUTOVER_RUNBOOK.md` §4.3 第 5 步的结案 SQL 在事务内将该笔账本的 `tracker_reconcile_needed` 更新为 `FALSE`（影响行数不是 1 时回滚）。
     2. 用测试 Google 账号重新连接、授予写权限并绑定测试子日历后，在隔离测试栈运行 `richard_earnings.py --workspace-dir <测试工作区根目录> --json self-test --expect-backend official_mcp` 确认恢复正常。
     - **判定标准**：受管测试日程已手工清理、普通个人日程保留、该笔已核对的工作区事件 ID 引用已移除、待清理账本已结案且重新连接后只读自检通过。
2. **阶段 B1（生产核验——不增删日程）**：按 `scripts/dalton/ops/prod/EARNINGS_CALENDAR_CUTOVER_RUNBOOK.md` §1 第 1 步执行 `prod-readonly-check --require-write --check-legacy-health`，通过标准以手册为准。探针不增删日程；OAuth 刷新可能更新令牌与连接状态。
3. **阶段 B2（生产限定 `[PROBE-<uuid>]` 写入往返——独立显式子命令；本节是该签核步骤的唯一说明，手册引用这里）**：
   - 运维确认执行切流签核时，显式运行写入往返子命令。探针先固定预检通过的连接身份、授权代次与目标子日历并显式传入执行器（当前连接或子日历变更时立即拒绝执行）；新标记样本与 `"Scanned "`、`"扫描日期："` 两种历史标记样本均走同一个执行器创建与删除；三种样本在删除前均执行完整翻页找回并逐条经 `get_event` 核对完整标记；跨通道读回通过运行中的研究桥受限 `gws` 子进程（`POST /internal/tracker-calendar/legacy-gws` 的 `get_event`）完成；删除后仅将 `get_event` 返回的明确 HTTP `404` / `410` 搭配完整翻页 `list_events` 零命中视作已彻底删除（返回不同事件 ID 或其他状态均判异常）：

   ```bash
   set -a && source .env && set +a
   .venv/bin/python scripts/dalton/ops/gws_migration_probe.py prod-write-roundtrip
   ```

   - 若任一步结果不确定或清理未确认彻底消失，命令以非零退出码终止并输出脱敏 `recovery_info`（仅含 `marker`、`event_ids` 与 `calendar_hint`）；按提示手工核对清理后再重试。
4. **阶段 B3（切流前隔离测试栈官方通道技能自检与受控干跑）**：
   - 切流前生产后端与研究桥仍运行 `DALTON_GCAL_BACKEND=legacy_gws`；先在**隔离测试栈**（后端与测试研究桥均配置为 `DALTON_GCAL_BACKEND=official_mcp`，绑定专用测试属主与测试子日历）验证沙箱技能全链路走通 `official_mcp`：
   - 在隔离测试栈的财报周扫测试工作区运行只读自检 `self-test`（验证沙箱→研究桥→后端门控→`official_mcp`→`_gcal_finish` 的 `health_check` 链路；不传名单路径时只核日历通道，输出 `calendar_only: true`、`calendar_ok: true`、`backend: "official_mcp"`、`backend_matched: true`）：

   ```bash
   python3 .agents/skills/dalton-richard-earnings/scripts/richard_earnings.py \
     --workspace-dir <隔离测试栈工作区根目录> --json self-test --expect-backend official_mcp
   ```

   - 在隔离测试栈处于 `running` 状态的受控自动化运行上下文中执行只读干跑（验证非健康操作 `list_events`、沙箱 6 元组签名透传与自动化执行门控；不增删日程、保持本地 `watchlist.json` 原状，OAuth 刷新可能更新令牌与连接状态）：

   ```bash
   python3 .agents/skills/dalton-richard-earnings/scripts/richard_earnings.py \
     --workspace-dir <隔离测试栈工作区根目录> --coverage-file <本轮名单路径（运行唤醒说明中给出）> --json dry-run
   ```

   - 核对输出满足 `ok: true`、`calendar_ok: true`、`list_events_ok: true`、`declared_sources_present: true`、`universe_ok: true` 且 `backend: "official_mcp"`。
   - **生产环境 B3 通道核验**：切换后按 `scripts/dalton/ops/prod/EARNINGS_CALENDAR_CUTOVER_RUNBOOK.md` §3 第 3、4 步执行；生产不另做受控干跑，恢复周扫后按同一手册 §3 第 5 步核对第一次周六正常运行。

5. **探针未通过时的预案 A 决策步骤与时间点**：
   - 当前预案 A 的替代执行器（`official_gwscli` 与飞书专用财报子日历）处于**未就绪、按需开发**状态，仅在探针①受阻时启动开发：
     1. **2027-01-08 前（最晚决策日）**：若探针①任一子项未通过（如官方 MCP 无人值守写操作返回 `elicitation_required`），保持 `DALTON_GCAL_BACKEND=legacy_gws` 运行周六周扫，立即拍板启动预案 A；
     2. **首选路径（2027-01-15 前切流）**：开发并上线 `/api/v1/dalton/mcp/tracker-calendar` 的 `official_gwscli` 执行器分支，复用同一 `dalton-workspace` `is_agentic` OAuth 凭据，在 **2027-01-15** 前完成探针与切流；
     3. **兜底路径（2027-01-24 前切流）**：若 `official_gwscli` 同样受阻，将周扫写入切至属主本人的飞书专用财报子日历（或属主私密线程单张合并确认卡），于 **2027-01-24** 前完成切换；预案 A 触发后 `legacy_gws` 最长保留至 **2027-01-24**；
     4. **2027-01-31 前停用条件**：新通道（`official_mcp`、`official_gwscli` 或飞书财报子日历）稳定完成实跑对账且确认周扫零报错后，在 **2027-01-31** 前停用并下线财报 `legacy_gws` 分支。

### 8.3 五步切换流程（`legacy_gws` → `official_mcp`）

1. **第 1 步——暂停财报周扫自动化**：
   - **推荐方式（网页操作）**：管理员登录 `https://<部署域名>`，进入「自动化」面板找到 `richard-earnings` 并点击 **「暂停」**；以接口返回的 `status: "paused"` 为准（仍有执行在途时面板先显示「运行中」，排空后才显示「已暂停」，见手册 §2 第 1 步）。
   - **备选方式（无回显读取 + `mktemp` 私有配置文件，兼容公司级自动化配置版本校验）**：使用 `umask 077 && mktemp` 创建随机私有配置文件并绑定 `trap` 清理，无回显读入管理员令牌后先后查询 `config_version` 并调用 `/pause`：

   ```bash
   set -a && source .env && set +a
   AUTH_CFG="$(umask 077 && mktemp)"
   trap 'rm -f "${AUTH_CFG}"' EXIT INT TERM
   printf '请输入管理员会话令牌（输入过程隐藏）：'
   IFS= read -r -s ADMIN_JWT && printf '\n'
   printf 'header = "Authorization: Bearer %s"\n' "${ADMIN_JWT}" > "${AUTH_CFG}"
   unset ADMIN_JWT
   # 1) 读取当前 config_version（公司级自动化暂停/恢复需附带 expected_config_version）
   CONFIG_VER=$(curl -fsS -K "${AUTH_CFG}" \
     "http://127.0.0.1:8000/api/v1/automations/${DALTON_TRACKER_CALENDAR_AUTOMATION_ID}" \
     | .venv/bin/python -c "import json,sys; print(json.load(sys.stdin)['config_version'])")
   # 2) 附带 expected_config_version 暂停并核对返回状态为 paused
   curl -fsS -K "${AUTH_CFG}" -X POST \
     -H "Content-Type: application/json" \
     "http://127.0.0.1:8000/api/v1/automations/${DALTON_TRACKER_CALENDAR_AUTOMATION_ID}/pause" \
     -d "{\"expected_config_version\": ${CONFIG_VER}}"
   rm -f "${AUTH_CFG}"
   trap - EXIT INT TERM
   ```

2. **第 2 步——排空并复查**：按 `scripts/dalton/ops/prod/EARNINGS_CALENDAR_CUTOVER_RUNBOOK.md` §2 第 2–4 步执行：排空后回到 §2 第 2、3 步复查那一轮周六执行的最终状态与对应 apply.json。手册 §2 全部通过才进入第 3 步。
3. **第 3 步——按「先后端、后研究桥」顺序更新变量并重启生效**：按 `scripts/dalton/ops/prod/EARNINGS_CALENDAR_CUTOVER_RUNBOOK.md` §3 第 1、2 步执行。
4. **第 4 步——暂停窗口内执行生产 B3 通道冒烟核验**：按 `scripts/dalton/ops/prod/EARNINGS_CALENDAR_CUTOVER_RUNBOOK.md` §3 第 3、4 步执行；任一项未通过，保持自动化暂停并按第 8.5 节回退。
5. **第 5 步——恢复财报周扫自动化并核对第一次周六正常运行**：按 `scripts/dalton/ops/prod/EARNINGS_CALENDAR_CUTOVER_RUNBOOK.md` §3 第 5 步执行，不手动触发运行。

### 8.4 14 天观察期核查项

切换生效次日起进入 **14 天生产观察期**（至少覆盖 2 次周六 07:00 ET 实跑，最晚窗口为 `2027-01-16` 至 `2027-01-30`），重点核查以下五项：

1. **周六实跑与产出**：每周六 `richard-earnings` 自动化状态为 `completed`，推送卡片与工作区 `state/richard-earnings/watchlist.json`、`scans/*/apply.json` 正常落盘。
2. **后端与研究桥日志**：确认 `POST /api/v1/dalton/mcp/tracker-calendar` 均走 `official_mcp` 成功返回，日志中无 `elicitation_required`、`tracker_calendar_write_scope_missing`、`needs_reauth` 或 `not_authorized` 报错。
3. **日历增删一致性**：抽查 Google 财报子日历当周新增与改期删除的日程，确认事件标题、时间（EST/EDT）与 `Created by Dalton earnings tracker` 标记与 `apply.json` 一致。
4. **属主令牌自动续期**：确认属主 Google 日历连接状态持续保持 `connected`，12 小时健康巡检与自动续期正常。
5. **Google Cloud 配额水位**：在 `dalton-workspace` 控制台确认 Calendar MCP 每日请求量处于免费标准档低水位（5,000 次/天上限内）。

### 8.5 回退步骤（`official_mcp` → `legacy_gws`）

观察期内如需切回 `legacy_gws`，按 `scripts/dalton/ops/prod/EARNINGS_CALENDAR_CUTOVER_RUNBOOK.md` §5 执行：先暂停并排空，按手册 §5 的顺序（先宿主：研究桥，以及配置了该变量的研究宿主；后后端）切回变量并重启，再用 `prod-readonly-check --legacy-only` 与技能 `self-test --expect-backend legacy_gws` 做独立回退自检，最后恢复自动化。若在 **2027-01-08** 后因预案 A 回退，`legacy_gws` 最长保留至 **2027-01-24**。

### 8.6 财报属主断开后的人工清理

财报日历属主在 Dalton 断开或触发官方确认撤权后，清理账本 `dalton_integration_purge_ledger` 新增一笔 `tracker_reconcile_needed = TRUE` 的待清理记录（含断开时绑定的 `tracker_calendar_id`，路径为 `purged_max_turn_by_thread->'_tracker_context'->>'tracker_calendar_id'`）。属主仅在 Google 账号里撤权、连接处于 `needs_reauth`（刷新返回 `invalid_grant`）时不新增账本，按手册 §4.1 处理（先暂停并排空，属主重新授权后重跑探针与技能自检，通过后再恢复周扫）。完整步骤以 `scripts/dalton/ops/prod/EARNINGS_CALENDAR_CUTOVER_RUNBOOK.md` §4 为准，顺序是先暂停并排空、再清理、后重新连接：

1. **先暂停并排空财报周扫**：按手册 §2 第 1、4 步。
2. **按待清理账本确定授权代次时间窗与子日历**：按手册 §4.3 第 1 步。
3. **按候选规则列出并删除旧代次日程**：按手册 §4.3 第 2、3 步（唯一的候选规则）。
4. **仅移除该笔已核对的工作区事件引用**：按手册 §4.3 第 4 步，包括同步更新 `workspace_files` 快照。
5. **按单笔 `purge_id` 事务内结案并复核恢复**：按手册 §4.3 第 5、6 步。

### 8.7 下线财报 `legacy_gws` 分支步骤（2027-01-31 前）

1. **确认停用前置条件达标**：确认 `official_mcp` 已稳定观察满 14 天且至少 2 次周六实跑全部正常（若走预案 A，则确认替代执行器或飞书财报子日历已完成切换并通过实跑对账，且 `legacy_gws` 保留期限在 2027-01-24 前结束）。
2. **清理财报 `legacy_gws` 代码分支**：
   - 在 `src/dalton/integrations/tracker_calendar.py` 与 `src/dalton/app/tracker_calendar_router.py` 中移除 `execute_tracker_calendar_legacy_gws` 及 `legacy_gws` 分支，将 `src/dalton/settings.py` 的 `get_dalton_gcal_backend()` 收敛为默认并仅接受目标通道。
   - 在 `scripts/dalton/researchdata_bridge.py` 中移除 `gcal` 的本地 `_gcal_run` 与 `/internal/tracker-calendar/legacy-gws` 路由，保留薄转发层与 `_gcal_finish`。
   - 更新 `tests/unit/dalton/test_tracker_calendar_s4.py` 与相关单测，执行 `scripts/dalton/pr_baseline.sh` 通过后合并并按第 1.4 节发布（含 `--bridge`）。
3. **宿主机 `~/.config/gws/` 归档条件**：
   - 宿主机 `~/.config/gws/` 由财报日历通道与晨晚报邮件通道共用。待财报日历通道与晨晚报飞书双邮箱通道均完成观察期并退出全部 `legacy_gws*` 模式，且 `state/research-images/queue/*.json` 中 `kind == "gmail"` 待处理队列清零后，再统一归档并移除宿主机 `~/.config/gws/`。

## 9. 飞书邮件切流

本节用于 Everflow 生产环境把晨晚报（`market-digest`）的卖方邮件来源从 Gmail 切到属主本人的飞书邮箱。切换开关是后端 `.env` 里的 `DALTON_MAIL_INGEST_BACKEND`：

| 取值 | 正式晨晚报的邮件来源 | 用途 |
|---|---|---|
| `shadow_compare_user_only` | Gmail | 切流前的影子对账（shadow compare）：正式稿照常读 Gmail，另外读一遍飞书邮箱并逐封比对，比对结果不进正式稿 |
| `feishu_user_only` | 属主本人飞书邮箱 | 切流后的生产模式 |
| `legacy_gws` | Gmail | 不做影子对账的原始模式 |

公共邮箱获批后的路线是 `feishu_user_prod_plus_public_shadow`（正式稿继续读个人飞书邮箱，公共邮箱做影子对账）→ 双邮箱生产模式 `feishu_mail`。这条路线需要配置 `DALTON_FEISHU_PUBLIC_MAILBOX_ID`，探针的 `--backend` 取值也不同，具体步骤在公共邮箱获批时补写。各取值的完整含义见 [google-workspace-official.md](./features/google-workspace-official.md) §7.4。

以下命令都在生产 checkout 根目录执行。每个新终端先加载环境变量，并从研究宿主的 LaunchAgent 配置读出研究目录、研究代码目录和 Python：

```bash
set -a && source .env && set +a
RH_PLIST=~/Library/LaunchAgents/com.dalton.research-host.plist
RESEARCH_HOME="$(/usr/libexec/PlistBuddy -c 'Print :EnvironmentVariables:DALTON_RESEARCH_HOME' "$RH_PLIST")"
RESEARCH_CODE="$(/usr/libexec/PlistBuddy -c 'Print :EnvironmentVariables:DALTON_RESEARCH_CODE' "$RH_PLIST")"
RESEARCH_PY="$(/usr/libexec/PlistBuddy -c 'Print :ProgramArguments:0' "$RH_PLIST")"
```

下面两条探针命令都带 `--research-home "$RESEARCH_HOME"`，保证它们和研究宿主读写同一个目录。

### 9.1 什么算一个绿班次

每个班次跑完影子对账后，宿主机写两份文件：

- **对账报告**：`$RESEARCH_HOME/state/mail-ingest/shadow_reports/shadow_<日期>_<AM|PM>_<执行编号>.json`。
- **裁决文件**（verdict，探针以它为准）：`$RESEARCH_HOME/state/mail-ingest/shadow_verdicts/verdict_<执行编号>.json`。

一个班次算绿，要同时满足：

1. 该班次的定时任务执行状态是 `completed`。
2. 裁决文件里 `verdict` 是 `"green"`，`ok`、`all_green`、`report_written` 都是 `true`，`report_sha256` 与对账报告一致。
3. 对账报告里 `all_green`、`shift_succeeded`、`shadow_scan_complete`、`prod_scan_complete` 都是 `true`，两边都没有未配对的邮件、读取失败或重复冲突，`rules_version` 是当前版本。

探针把每个班次是否算绿写在 `shifts[].eligible_green`，不绿的原因写在 `shifts[].reasons`（来自裁决文件的 `reason` 和 `all_green_reasons`）。常见原因：

- `shadow_epoch_check_failed:<异常类型>:<原因码>(status=…;detail=…)`：对账结束前核对飞书授权失败，例如 `token_refresh_failed`。
- `integration_epoch_revoked`：属主的飞书授权已失效或换了账号。
- `shadow_scan_failed:<异常类型>:<原因码>(…)`：扫描飞书邮箱时代理返回失败，例如 `mailbox_not_allowed`、`http_503`、`feishu_<错误号>`。
- `shadow_duplicate_message_conflict`：同一封飞书邮件读到两份内容不一致的副本。
- `execution_failed`、`missing_shadow_report`、`shadow_verdict_missing`：班次本身没跑完，或报告、裁决文件没写下来。

正式稿无法解码、又没有可用备份时，这个班次以 `formal_snapshot_undecodable` 失败，原文件原样保留，这个班次不算绿。

### 9.2 切流前置条件

1. `DALTON_MAIL_INGEST_BACKEND=shadow_compare_user_only` 已经在生产运行，属主飞书邮箱在网页上显示已连接，晨报、晚报两条定时任务都处于启用状态。
2. **连续 6 个绿班次**：

   ```bash
   .venv/bin/python scripts/dalton/ops/gws_migration_probe.py mail-shadow-streak \
     --backend shadow_compare_user_only --research-home "$RESEARCH_HOME"
   ```

   - 交易所休市、当天不开班的日期用 `--holiday YYYY-MM-DD` 逐个传入。
   - 通过：退出码 `0`，`ready_for_cutover: true`，输出的 `schedules` 同时列出 `AM` 和 `PM` 两条定时任务，`shifts` 末尾 6 项的 `eligible_green` 都是 `true`。
   - 退出码 `2` 表示还没攒够，按 `shifts[].reasons` 排查后继续观察。

### 9.3 切换步骤（Gmail → 飞书）

1. **暂停晨报、晚报两条定时任务**：管理员在网页「自动化」面板逐条点击「暂停」，以接口返回的 `status: "paused"` 为准。
2. **排空在途班次**：

   ```bash
   .venv/bin/python scripts/dalton/ops/gws_migration_probe.py drain \
     --target mail --wait-seconds 600 --research-home "$RESEARCH_HOME"
   ```

   - 命令从 `.env` 的 `DALTON_MARKET_DIGEST_AM_AUTOMATION_ID`、`DALTON_MARKET_DIGEST_PM_AUTOMATION_ID` 读取两条任务的编号，`echo "${DALTON_MARKET_DIGEST_AM_AUTOMATION_ID:+am_set} ${DALTON_MARKET_DIGEST_PM_AUTOMATION_ID:+pm_set}"` 输出 `am_set pm_set` 即两条都在；缺哪条就用 `--automation-id <编号>` 把两条都传上（晨报、晚报各一次）。
   - 通过：退出码 `0`、`drained: true`。退出码 `2` 表示还有班次在跑，保持暂停，等它结束后重跑本步。
3. **补齐去重键**：把已从 Gmail 入库的邮件登记到去重表，飞书第一个班次回看 48 小时时会跳过这些邮件：

   ```bash
   DALTON_RESEARCH_HOME="$RESEARCH_HOME" DALTON_RESEARCH_CODE="$RESEARCH_CODE" "$RESEARCH_PY" \
     "$RESEARCH_CODE/skills/market-digest/scripts/market_digest_cli.py" --json backfill-dedupe-keys
   ```

   - 通过：`ok: true`，`errors` 和 `retryable_errors` 都是 `0`。`retryable_errors` 大于 `0` 时稍后重跑本步，命令可以重复执行。
4. **改开关并重建后端容器**：把 `.env` 里的 `DALTON_MAIL_INGEST_BACKEND` 改为 `feishu_user_only`，按 §2 重建 `backend`：

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.dalton.yml up -d --force-recreate backend
   ```

   宿主机服务同时接受两种模式，切换时只改后端。
5. **恢复两条定时任务**：在「自动化」面板逐条点击「恢复」，以返回的 `status: "active"` 为准。等下一个班次自动运行，不手动触发。

### 9.4 切换后核对

1. 后端已生效的模式：

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.dalton.yml exec backend printenv DALTON_MAIL_INGEST_BACKEND
   ```

   输出 `feishu_user_only`。
2. 第一个班次跑完后，「自动化」面板里这个班次的状态是 `completed`。这个班次没有新邮件时，正式稿可以保持不变。
3. 班次写了新的正式稿 `$RESEARCH_HOME/skills/market-digest/output/digest_<日期>_<AM|PM>.json` 时，里面的 `mail_commit.ingest_backend` 是 `feishu_user_only`。

切换生效后进入 **14 天观察期**，期间至少要有 18 个正常班次。观察期内每天看一次班次状态与推送；出现失败班次时按 §9.5 判断是否切回。

### 9.5 切回 Gmail

1. 按 §9.3 第 1、2 步暂停并排空。
2. 把 `.env` 里的 `DALTON_MAIL_INGEST_BACKEND` 改为 `shadow_compare_user_only`（切回 Gmail 并继续影子对账）或 `legacy_gws`，按 §9.3 第 4 步重建 `backend`。
3. 按 §9.3 第 5 步恢复定时任务，再按 §9.4 第 1、2 步核对：模式是切回后的取值，班次状态是 `completed`。

切回后，Gmail 拉到的邮件如果已经由飞书入库，只补打 Gmail 标签，不再重复入库，也不进正式稿。再次切流前按 §9.2 重新攒满 6 个绿班次，只数切回时间之后运行的班次（`shifts[]` 里每项带有班次日期和计划时间）：切换期间一个班次都没跑时，探针会把切换前的绿班次接着算进来。
