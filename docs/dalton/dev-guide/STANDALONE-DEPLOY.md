# Dalton 独立核心版部署手册

本手册面向在独立 Linux（类 Unix 开源操作系统）服务器上部署与运维 **Dalton 独立核心版（Standalone Core，自包含核心安装形态）** 的管理员，覆盖系统准备、首次安装、HTTPS（超文本传输安全协议）配置、本地账号、模型密钥以及备份、恢复与平滑升级流程。

---

## 1. 系统要求

### 1.1 软硬件基线

| 项目 | 最低 / 推荐要求 | 说明 |
|---|---|---|
| 操作系统 | Ubuntu 22.04 / 24.04 LTS 或 Debian 12（64 位 Linux） | 使用专用于运行 Dalton 的独立云主机或虚拟机 |
| Docker Engine（容器运行时引擎） | **≥ 28.0** | 保障宿主机 `127.0.0.1` 回环端口发布与同网段主机隔离 |
| Docker Compose（多容器编排工具） | **≥ v2.24.4**（插件版 `docker compose`） | 支持 `!reset` / `!override` 编排覆盖语法 |
| CPU（中央处理器）与内存 | 4 核 CPU / **≥ 8 GiB 内存**（推荐 16 GiB） | 同时运行后端、PostgreSQL（开源关系型数据库）、Valkey（BSD-3-Clause 兼容 Redis 协议的内存键值缓存，服务名保留为 `redis`）、MinIO（兼容 S3 协议的开源对象存储服务）与代码沙箱容器 |
| 可用磁盘 | **≥ 30 GiB**（推荐 ≥ 80 GiB SSD） | 存放镜像、沙箱层、上传文件与本地滚动备份 |
| 基础命令行工具 | `bash`、`openssl`、`curl`、`tar`、`rsync`、`python3`、`make`、`sha256sum` | 供初始化、配置向导、备份、恢复与升级/回滚脚本调用 |

验证主机容器环境版本：

```bash
docker --version
docker compose version
```

### 1.2 网络与端口要求

| 部署模式 | 需放行的入站 TCP（传输控制协议）端口 | Compose 编排文件 |
|---|---|---|
| 本机回环 HTTP 试用（`DALTON_TLS_MODE=loopback`，默认） | 仅本机 `127.0.0.1:8088` | `docker-compose.yml` + `docker-compose.core.yml` |
| 本机回环 HTTPS（`DALTON_TLS_MODE=internal` / `custom`） | 仅本机 `127.0.0.1:18080` 与 `127.0.0.1:18443`（IPv6 回环 `::1` 为 `[::1]:18080` / `[::1]:18443`） | 额外附加 `deploy/standalone/docker-compose.tls.yml`（IPv6 附加 `deploy/standalone/docker-compose.tls.ipv6.yml`） |
| 公网自动 HTTPS（`DALTON_TLS_MODE=auto`） | **80**（ACME 验证与跳转）与 **443**（HTTPS），监听 `0.0.0.0`（IPv6 为 `[::]`） | 额外附加 `deploy/standalone/docker-compose.tls.yml`（IPv6 附加 `deploy/standalone/docker-compose.tls.ipv6.yml`） |
| 企业内网 HTTPS（`DALTON_TLS_MODE=internal` / `custom`） | **80** 与 **443**（内网可达），监听 `0.0.0.0`（IPv6 为 `[::]`） | 额外附加 `deploy/standalone/docker-compose.tls.yml`（IPv6 附加 `deploy/standalone/docker-compose.tls.ipv6.yml`） |

> **对外发布范围说明**：`scripts/standalone/init.sh` 按 `--domain` 自动写入认证模式与监听地址（`DALTON_EDGE_TLS_BIND`）。回环域名（`localhost`、`127.0.0.1`、`::1`）监听本机回环地址（`127.0.0.1` 或 `[::1]`），用于单机试用。公网域名、企业内网域名和局域网 IP 在执行 `init.sh` 时会自动启用本地多用户登录（写入 `DALTON_AUTH_MODE=local` 与 `VITE_DALTON_AUTH=local`），并将 `DALTON_EDGE_TLS_BIND` 设为 `0.0.0.0`（IPv6 设为 `[::]`），通过 `deploy/standalone/docker-compose.tls.yml`（IPv6 使用 `deploy/standalone/docker-compose.tls.ipv6.yml`）对外监听；部署前在宿主机防火墙和云安全组放行入站 TCP 80 与 443 端口，并带 `VITE_DALTON_AUTH=local` 构建并启动整套服务。`edge`（含 TLS 叠加文件）与 `backend` 启动时均会校验认证模式与监听地址：对外监听请启用 `DALTON_AUTH_MODE=local`，单机试用请监听回环地址。

> **基础镜像版本固定说明**：独立版直接拉取的运行时与边缘网关镜像（`valkey/valkey:8-alpine`、`cgr.dev/chainguard/minio` 以及 `deploy/standalone/Dockerfile.edge` 中的 `node:24-alpine` 与 `caddy:2.9.1-alpine`）均已按不可变 SHA-256 摘要固定版本。PostgreSQL（`scripts/dalton/Dockerfile.postgres` 的 `postgres:18`）、后端（`scripts/dalton/Dockerfile.dalton` 的 `node:24-alpine`、`python:3.13-slim`、`ghcr.io/astral-sh/uv:latest`）与沙箱（`Dockerfile.sandbox` 的 `ubuntu:24.04`）的基础镜像与上游及多架构构建共享，且构建阶段通过 `apt-get` 拉取滚动安全更新，因此仍使用可变主版本标签（详见根目录 `NOTICE`）。如需在严格离线或冻结基线环境中部署，请提前构建并通过私有镜像仓库同步固定摘要后的产物镜像，升级时附加 `--skip-build`。

后端服务（`backend`）、数据库（`postgres`）、缓存（`redis`，运行 Valkey 8）和对象存储（`minio`）均运行在固定子网 `core_internal`（默认 `172.31.250.0/24`，可通过 `DALTON_CORE_INTERNAL_SUBNET` 覆盖）中，所有外部请求统一经边缘网关 `edge`（Caddy）进入。`docker-compose.core.yml` 直接由同一个 `DALTON_CORE_INTERNAL_SUBNET` 变量派生后端的 `DALTON_TRUSTED_PROXIES`（`init.sh` 只写入 `DALTON_CORE_INTERNAL_SUBNET` 和 `DALTON_TRUSTED_PROXY_HOPS=1`），因此调整子网后网络与可信代理始终保持一致，后端按 `X-Forwarded-For` 记录真实客户端 IP 并执行分 IP 限速。代码沙箱容器运行在独立隔离网络 `sandbox-net` 中，仅与后端通信。

### 1.3 Docker 套接字权限边界

核心版采用 DooD（Docker-outside-of-Docker，容器挂载宿主机套接字管理兄弟容器的方式），将 `/var/run/docker.sock` 挂载进 `backend` 容器以按需启停代码分析沙箱。持有该套接字等同于拥有宿主机 Docker 守护进程控制权，因此请在**专用于运行 Dalton 的独立主机或虚拟机**上部署，并将部署账号加入 `docker` 用户组：

```bash
sudo usermod -aG docker "$USER"
# 重新登录 SSH 会话使组权限生效
```

---

## 2. 首次安装

### 第 1 步：解压发行包

发行压缩包内自带单一顶层目录 `dalton-core-<短提交号>/`。将压缩包上传到服务器后，使用 `--strip-components=1` 展开到目标部署目录（以下以 `/opt/dalton` 为例）：

```bash
mkdir -p /opt/dalton
tar -xzf dalton-core-<version>.tar.gz --strip-components=1 -C /opt/dalton
cd /opt/dalton
```

直接执行 `tar -xzf dalton-core-<version>.tar.gz` 时，文件会解出到当前目录下的 `dalton-core-<短提交号>/` 子目录中。

### 第 2 步：运行初始化脚本

独立核心版提供两条清晰的安装路径：

- **路径 A：标准登录部署（推荐，公网 HTTPS、企业内网 TLS 或全新本机回环安装，均默认 `DALTON_AUTH_MODE=local`）**：运行 `init.sh` 进行全新安装时（包括 `--domain localhost`），脚本默认写入 `DALTON_AUTH_MODE=local` 与 `VITE_DALTON_AUTH=local`（确保经 Caddy 反向代理的请求通过认证），生成全套随机密钥与一次性 `BOOTSTRAP_SETUP_TOKEN` 写入 `.env`（权限 `0600`），并按需构建代码沙箱镜像 `langalpha-sandbox:latest`。启动后依次在网页完成 `/setup/admin` 管理员自举、`/setup/model` 首个模型配置，即可直接前往 **「设置 → 团队管理 → 集成凭据」** 网页管理第三方连接器凭据，全程无需手工修改 `.env`。
- **路径 B：遗留 `oss` 配置迁移（已有 `.env` 显式设为无所有者密钥的 `DALTON_AUTH_MODE=oss`）**：该遗留配置经 Compose Caddy `edge` 转发时，所有者 API 与 WebSocket 鉴权会返回 `HTTP 401`（`init.sh` 亦会告警提示）；请按 §4.1 在 `.env` 中切换为 `DALTON_AUTH_MODE=local` 与 `VITE_DALTON_AUTH=local`、移除 `DALTON_ALLOW_DEV_OSS_AUTH`，重新构建 `backend` 与 `edge` 并启动，随后打开 `/setup/admin` 创建管理员账号。

执行 `scripts/standalone/init.sh`：

```bash
# 公网域名部署（启用本地登录、自动 HTTPS 与 0.0.0.0 监听）
bash scripts/standalone/init.sh --domain dalton.example.com

# 企业内网部署（启用本地登录、内部 CA HTTPS 与 0.0.0.0 监听）
bash scripts/standalone/init.sh --domain dalton.internal --tls-mode internal

# 本机回环 HTTP 试用（仅发布 127.0.0.1:8088）
bash scripts/standalone/init.sh --domain localhost

# 本机回环内部 CA HTTPS（仅发布 127.0.0.1:18080 与 127.0.0.1:18443）
bash scripts/standalone/init.sh --domain localhost --tls-mode internal
```

全新回环安装默认已写入 `DALTON_AUTH_MODE=local` 与 `VITE_DALTON_AUTH=local`，直接执行第 4 步构建与启动后，打开 `http://127.0.0.1:8088/setup/admin` 创建首位管理员即可（仅遗留 `oss` 配置文件需要按 §4.1 切换后重建）。

首次构建代码沙箱镜像通常需要 20–40 分钟。若希望先完成配置再另行构建沙箱镜像，可附加 `--skip-sandbox-build`，随后手动执行：

```bash
docker build -f Dockerfile.sandbox --build-arg INSTALL_AGENT_BROWSER=0 -t langalpha-sandbox:latest .
```

### 第 3 步：配置模型密钥与可选数据源

运行交互式配置向导写入大模型 API Key（应用编程接口密钥）及可选数据源：

```bash
make config
```

也可先启动服务，再在浏览器首次引导页中配置模型密钥（详见第 5 节）。

### 第 4 步：构建镜像、启动核心服务栈并核验状态

为确保所有命令始终作用于当前部署实例，本手册所有 `docker compose` 命令均显式指定 `-p <项目名> -f <文件>... --env-file .env`，其中 `<项目名>` 从当前目录 `.env` 的 `COMPOSE_PROJECT_NAME` 读取（`init.sh` 默认按部署目录名写入，部署在 `/opt/dalton` 时默认为 `dalton`）。构建命令前附加 `env -u VITE_DALTON_AUTH`，确保 Compose 直接使用 `.env` 中的认证模式而不受当前 shell 环境变量干扰。先执行 `build` 单次构建后端、边缘网关与数据库镜像（`crawler`、`migrate`、`minio-init` 共用 `backend` 构建出的 `dalton-core-backend:local`），再执行 `up -d` 启动全套服务：

```bash
cd /opt/dalton
PROJECT_NAME="$(python3 -c 'import re; m=[re.match(r"^\s*(?:export\s+)?COMPOSE_PROJECT_NAME\s*[=:]\s*[\"'"'"']?([^\"'"'"'#\s]+)", l) for l in open(".env")]; vals=[x.group(1) for x in m if x]; print(vals[-1] if vals else "")')"
test -n "$PROJECT_NAME"

# 回环 HTTP 模式
env -u VITE_DALTON_AUTH docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env build
docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env up -d

# 启用 HTTPS 模式（IPv6 回环替换为 deploy/standalone/docker-compose.tls.ipv6.yml）
env -u VITE_DALTON_AUTH docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml -f deploy/standalone/docker-compose.tls.yml --env-file .env build
docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml -f deploy/standalone/docker-compose.tls.yml --env-file .env up -d
```

启动流程按顺序完成：
1. 拉起 `postgres`（含 `pgvector` 向量扩展）、`redis`（Valkey 8）与 `minio`；
2. 运行一次性容器 `minio-init` 幂等初始化内置对象存储：默认启用主桶 `dalton-storage`（开启版本控制、生命周期规则与 `avatars/*` 当前版本只读策略）与私有辅桶 `chat-uploads`（开启版本控制与辅桶生命周期规则）；配置外部 S3 兼容主桶时跳过外部建桶并仅初始化内置辅桶，设置 `STORAGE_PROVIDER=none` 时仅初始化 `chat-uploads`；
3. 运行一次性容器 `migrate` 通过 PostgreSQL 咨询锁串行执行上游与 Dalton 两条 Alembic（数据库表结构迁移工具）迁移链至最新版本；
4. 启动 `backend`、`crawler` 与 `edge`。

查看所有服务状态与后端健康检查（启用 HTTPS 时一并加上 `-f deploy/standalone/docker-compose.tls.yml`）：

```bash
docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env ps
docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env exec -T backend curl -sf http://127.0.0.1:8000/health
```

---

## 3. HTTPS 配置

边缘网关 `edge` 基于 `deploy/standalone/Caddyfile` 与 `deploy/standalone/modes/*.caddy`，通过 `.env` 中的 `DALTON_TLS_MODE` 切换四种运行模式。四种模式共享同一套路由与安全边界（剥离外部 `X-Service-Token` / `X-User-Id` 请求头、屏蔽内部中继接口与 `/health`/`/docs`/`/metrics`、访问日志过滤 `?token` 与响应 `Location` 头）。证书与私钥持久化保存在 Compose 逻辑卷 `dalton-caddy-data` 中；宿主机上实际卷名带有实例前缀，执行以下命令查找：

```bash
docker volume ls --filter name=dalton-caddy-data
```

### 3.1 本机回环 HTTP 试用模式（`loopback`，当前默认）

```bash
bash scripts/standalone/init.sh --domain localhost
env -u VITE_DALTON_AUTH docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml --env-file .env build
docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml --env-file .env up -d
```

此模式仅发布 `127.0.0.1:8088`（通过 `http://127.0.0.1:8088` 访问，或从本地电脑通过 `ssh -L 8088:127.0.0.1:8088 user@server` 转发访问），宿主机 80/443 端口保持空闲。

### 3.2 内部 CA HTTPS 模式（`internal`）

适用于企业内网域名、局域网 IP 与本机 HTTPS 验证。只在内网解析的域名（包括公网后缀下的内网子域名，如 `dalton.corp.example.com`）请在初始化时显式传入 `--tls-mode internal`。传入企业内网域名或局域网 IP 时，`init.sh` 自动启用本地登录（写入 `DALTON_AUTH_MODE=local`、`VITE_DALTON_AUTH=local`），默认将 `DALTON_EDGE_TLS_BIND` 设为 `0.0.0.0`（IPv6 地址字面量设为 `[::]`）并监听 80/443 端口；纯 IPv6 内网使用主机名时，请同时传入 `--bind '[::]'` 并使用 IPv6 叠加文件（`deploy/standalone/docker-compose.tls.ipv6.yml`）：

```bash
# 企业内网域名或 IPv4 局域网 IP（显式传入 --tls-mode internal，监听 0.0.0.0:80 与 0.0.0.0:443）
bash scripts/standalone/init.sh --domain dalton.corp.example.com --tls-mode internal
env -u VITE_DALTON_AUTH docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml -f deploy/standalone/docker-compose.tls.yml --env-file .env build
docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml -f deploy/standalone/docker-compose.tls.yml --env-file .env up -d

# 纯 IPv6 内网主机名（传入 --bind '[::]'，监听 [::]:80 与 [::]:443，使用 IPv6 叠加文件）
bash scripts/standalone/init.sh --domain dalton.corp.example.com --tls-mode internal --bind '[::]'
env -u VITE_DALTON_AUTH docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml -f deploy/standalone/docker-compose.tls.ipv6.yml --env-file .env build
docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml -f deploy/standalone/docker-compose.tls.ipv6.yml --env-file .env up -d

# 本机回环 HTTPS（绑定 127.0.0.1:18080 与 127.0.0.1:18443，HTTP 跳转自动携带 18443 端口并启用 HSTS）
bash scripts/standalone/init.sh --domain localhost --tls-mode internal
env -u VITE_DALTON_AUTH docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml -f deploy/standalone/docker-compose.tls.yml --env-file .env build
docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml -f deploy/standalone/docker-compose.tls.yml --env-file .env up -d
```

启动 `edge` 后，导出 Caddy 内部 CA（证书颁发机构）根证书并导入客户端或操作系统的受信任根证书库：

```bash
docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml -f deploy/standalone/docker-compose.tls.yml --env-file .env exec -T edge \
  cat /data/caddy/pki/authorities/local/root.crt > dalton-local-ca.crt
```

### 3.3 企业自有证书模式（`custom`）

将完整证书链 `cert.pem` 与私钥 `key.pem`（权限 `0600`）放入指定目录（默认为 `./deploy/standalone/certs`）后执行（传入企业域名时，`init.sh` 自动启用本地登录并将 `DALTON_EDGE_TLS_BIND` 设为 `0.0.0.0`）：

```bash
bash scripts/standalone/init.sh \
  --domain dalton.corp.internal \
  --tls-mode custom \
  --tls-cert-dir /etc/dalton/certs
env -u VITE_DALTON_AUTH docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml -f deploy/standalone/docker-compose.tls.yml --env-file .env build
docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml -f deploy/standalone/docker-compose.tls.yml --env-file .env up -d
```

> **自有证书备份与健康探测**：`backup.sh` 仅归档 Caddy 的 `/data` 卷，请单独做好 `DALTON_TLS_CERT_DIR`（含 `cert.pem` 与 `key.pem`）的备份与恢复。若证书由企业内部 CA 签发，在执行 `restore.sh` 和 `upgrade.sh` 时传入 `--ca-file <企业CA根证书.pem>` 完成 HTTPS 校验。

### 3.4 公网域名自动 HTTPS（`auto`）

公网域名部署可直接启用自动 HTTPS：`init.sh` 自动写入 `DALTON_AUTH_MODE=local`、`VITE_DALTON_AUTH=local`、`DALTON_TLS_MODE=auto`，默认将 `DALTON_EDGE_TLS_BIND` 设为 `0.0.0.0`（监听 80 与 443）：

1. 为目标域名（如 `dalton.example.com`）配置指向服务器公网 IPv4 的 `A` 记录，并使用默认的 IPv4 叠加文件（`deploy/standalone/docker-compose.tls.yml`）。需要同时提供 IPv4 和 IPv6 访问的场景，在本版本统一按 IPv4 发布（仅配置 `A` 记录并绑定 `0.0.0.0`）。域名只配置了 `AAAA` 记录时（无论服务器是否另有 IPv4 地址），在初始化时传入 `--bind '[::]'` 并使用 IPv6 叠加文件（`deploy/standalone/docker-compose.tls.ipv6.yml`）。
2. 在云安全组与系统防火墙放行入站 **TCP 80** 与 **TCP 443** 端口，并保持宿主机 80/443 端口空闲。
3. 初始化并构建启动整套服务，Caddy 通过 ACME 自动签发并续期证书：
   ```bash
   # 标准公网部署（配置 A 记录，按 IPv4 绑定 0.0.0.0 并使用默认 IPv4 叠加文件）
   bash scripts/standalone/init.sh --domain dalton.example.com
   env -u VITE_DALTON_AUTH docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml -f deploy/standalone/docker-compose.tls.yml --env-file .env build
   docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml -f deploy/standalone/docker-compose.tls.yml --env-file .env up -d

   # 纯 IPv6 主机（仅配置 AAAA 记录，传 --bind '[::]' 并使用 IPv6 叠加文件）
   bash scripts/standalone/init.sh --domain dalton.example.com --bind '[::]'
   env -u VITE_DALTON_AUTH docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml -f deploy/standalone/docker-compose.tls.ipv6.yml --env-file .env build
   docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml -f deploy/standalone/docker-compose.tls.ipv6.yml --env-file .env up -d
   ```

---

## 4. 首位管理员与账号管理

面向多人或外部网络部署时，使用本地多用户账号体系（基于 PostgreSQL 存储密码哈希、签发短期 JWT〔JSON 网络签名令牌〕与可轮换刷新会话）。执行 `init.sh` 传入公网域名、企业内网域名或局域网 IP 时，脚本会自动启用本地多用户账号模式。

### 4.1 启用本地多用户账号模式

- **从本机回环试用切到域名 HTTPS 与本地登录（推荐）**：先执行 `init.sh --domain …` 更新域名、TLS 模式、监听地址与本地登录配置，再携带对应的 TLS 叠加文件先 `build` 后 `up -d` 启动服务：
  ```bash
  # 示例：公网域名自动 HTTPS（内网域名加 --tls-mode internal；纯 IPv6 主机加 --bind '[::]'）
  bash scripts/standalone/init.sh --domain dalton.example.com

  # IPv4 HTTPS：附加 deploy/standalone/docker-compose.tls.yml
  env -u VITE_DALTON_AUTH docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml -f deploy/standalone/docker-compose.tls.yml --env-file .env build
  docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml -f deploy/standalone/docker-compose.tls.yml --env-file .env up -d

  # IPv6 HTTPS：附加 deploy/standalone/docker-compose.tls.ipv6.yml
  env -u VITE_DALTON_AUTH docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml -f deploy/standalone/docker-compose.tls.ipv6.yml --env-file .env build
  docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml -f deploy/standalone/docker-compose.tls.ipv6.yml --env-file .env up -d
  ```
- **在本机回环 HTTP 模式下单独启用本地登录**：在 `.env` 中写入以下两项，然后使用两个基础编排文件先 `build` 后 `up -d` 启动服务：
  ```dotenv
  DALTON_AUTH_MODE=local
  VITE_DALTON_AUTH=local
  ```
  ```bash
  # 本机回环 HTTP（仅使用 docker-compose.yml 与 docker-compose.core.yml）
  env -u VITE_DALTON_AUTH docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml --env-file .env build
  docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml --env-file .env up -d
  ```

### 4.2 创建首位管理员

1. 在服务器上从权限为 `0600` 的 `.env` 读取一次性自举口令（自后端首次启动写入起 24 小时内有效）：
   ```bash
   grep '^BOOTSTRAP_SETUP_TOKEN=' .env
   ```
2. 浏览器访问 `https://<您的域名>/setup/admin`（本机回环 HTTP 试用模式访问 `http://127.0.0.1:8088/setup/admin`）。
3. 填入自举口令、管理员邮箱、用户名与登录密码（长度至少 10 个字符）并提交。
4. 创建成功后，系统在同一数据库事务中写入管理员账号、角色与团队凭据持有人记录，并关闭自举入口（后续访问返回 `409 Conflict`）。

### 4.3 管理员运维命令行工具

当自举口令过期、连续输错 5 次触发锁定，或管理员忘记密码时，直接在服务器上通过容器内的运维 CLI（命令行界面）处理（`<项目名>` 从 `.env` 读取，启用 HTTPS 时加上 `-f deploy/standalone/docker-compose.tls.yml`）：

```bash
# 重新签发 24 小时有效的自举口令（仅在尚未完成自举前有效）
docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml --env-file .env exec -T backend \
  uv run --no-sync python -m src.dalton.auth.cli reissue-bootstrap-token

# 重置指定账号密码并立即撤销该账号全部既有登录会话
docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml --env-file .env exec backend \
  uv run --no-sync python -m src.dalton.auth.cli reset-password --email admin@example.com

# 为已有用户授予管理员角色
docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml --env-file .env exec -T backend \
  uv run --no-sync python -m src.dalton.auth.cli grant-admin --email member@example.com
```

### 4.4 邀请团队成员

首位管理员登录后，进入网页 **设置 → 团队管理 → 成员与权限**，在角色下拉框中选择 **内部成员（`internal`）**、**外部成员（`external`，默认选中）** 或 **管理员（`admin`）**，点击生成一次性邀请链接（默认 7 天有效）。受邀成员打开链接设置密码（至少 10 个字符）即可完成注册。

---

## 5. 模型密钥与可选数据源配置

Dalton 核心版采用 BYOK（Bring Your Own Key，自带模型密钥）模式，至少配置 1 个支持工具调用的大模型凭据即可开始研究对话。

### 5.1 配置方式

- **方式 A（网页向导，推荐）**：首次进入应用后在 `/setup` 引导页或 **设置 → 模型与供应商** 中填入主流模型提供商的 API Key（OpenAI、Anthropic、Google Gemini、DeepSeek 等），或添加自定义 OpenAI 兼容模型地址。密钥在数据库中经 `BYOK_ENCRYPTION_KEY` 加密保存。
- **方式 B（命令行向导）**：在服务器上运行 `make config`，按提示填写环境变量与默认模型，然后重建 `backend` 容器使新 `.env` 生效（启用 HTTPS 时一并附加对应的 TLS 叠加文件）：
  ```bash
  make config
  docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml --env-file .env up -d backend
  ```

> **`.env` 改动生效约定**：修改 `.env` 中的环境变量后，请执行 `docker compose ... up -d <service>` 重建对应容器以注入新环境（`docker compose restart` 会沿用容器创建时的旧环境快照）。

### 5.2 企业内网模型网关白名单

为防范 SSRF（服务端请求伪造），多用户本地认证模式下后端默认拦截指向私网或回环地址的自定义模型地址。如需接入企业内网自建模型网关，由运维管理员在 `.env` 中显式登记白名单地址（多个地址以英文逗号分隔），再执行 `docker compose ... up -d backend` 重建 `backend`：

```dotenv
DALTON_OPERATOR_LLM_ENDPOINTS=https://llm-gateway.corp.internal/v1
```

### 5.3 合规标识与可选增强密钥

在标准登录部署模式（`DALTON_AUTH_MODE=local`）下，管理员可直接前往网页 **「设置 → 团队管理 → 集成凭据」**（`/settings?tab=deploymentCredentials`）配置并测试下列常用集成凭据与全局项，保存后自动加密落库并同步至后端工作进程。全新安装执行 `scripts/standalone/init.sh` 时，`SANDBOX_PROVIDER`、`BRAND_NAME`、`DALTON_TIMEZONE` 与回环默认 `DALTON_INVITE_EMAIL_DOMAIN` 由代码默认值承接并可在网页「集成凭据」直接修改（在集成凭据里保存 `BRAND_NAME` 可更新后端品牌；更新静态前端品牌时，用 `VITE_BRAND_NAME` 重建 `edge` 镜像），部分由安装器写入 `.env` 的默认项会在行尾标注 `# generated-by: dalton-init-default`。如需通过服务器 `.env` 固定特定配置，在 `.env` 中写入对应项后执行 `docker compose ... up -d backend` 重建 `backend` 容器即可生效（网页界面会同步以只读徽标展示该环境变量来源）：

| 环境变量 | 用途 | 默认行为与生效说明 |
|---|---|---|
| `SEC_USER_AGENT` | 访问公开 SEC EDGAR（美国证券交易委员会电子数据收集分析检索系统）接口的合规身份，格式如 `Dalton ops@example.com` | 建议所有部署在网页填写；保存后后端与数据任务立即生效，新建或通过「管理计算机 → 更改规格」重新创建的工作区电脑加载新值 |
| `FMP_API_KEY` | 金融数据提供商 FMP（Financial Modeling Prep）密钥 | 留空时默认使用免密钥 Yahoo Finance 行情与 `dalton_sec` 美股财报工具；网页保存或换钥后后端立即生效，存量托管沙箱可通过「管理计算机」新建或「更改规格」重新创建电脑加载新密钥 |
| `TAVILY_API_KEY` / `SERPER_API_KEY` / `EXA_API_KEY` / `BOCHA_API_KEY` / `PARALLEL_API_KEY` / `FIRECRAWL_API_KEY` | 外网实时搜索与 Firecrawl 轮换密钥池 | 填写任意搜索引擎密钥后从下一轮对话起启用 `WebSearch`；留空时默认使用内置免密钥网页抓取器 |
| `SANDBOX_PROVIDER` | 新建工作区电脑默认代码沙箱提供商（`docker` / `daytona` / `e2b`） | 默认 `docker`（由 `agent_config.core.yaml` 提供）；网页切换后对后续新建的工作区电脑生效 |
| `BRAND_NAME` / `VITE_BRAND_NAME` | 自定义站点与智能体品牌名 | 默认 `Dalton`；在集成凭据里保存 `BRAND_NAME` 可更新后端品牌；更新静态前端品牌时，用 `VITE_BRAND_NAME` 重建 `edge` 镜像（例如 `--build-arg VITE_BRAND_NAME=<品牌>`） |
| `DALTON_TIMEZONE` | 部署默认时区与预算日结时区（如 `Asia/Shanghai`） | 默认 `UTC`；网页保存后从下一轮对话及后续默认时区预算日切生效 |

### 5.4 可选能力：独立语音转写服务（`--profile transcription`）与对象存储初始化

核心版内置开源语音转写服务 `transcription`（`python -m src.dalton.transcription_service`，监听容器内 `8965` 端口，镜像自带 `ffmpeg` 与 `ffprobe`，支持任意 OpenAI 兼容 Whisper 接口），通过 Compose `transcription` profile 按需开启，同时接入 `core_internal` 与 `sandbox-net` 网络。

#### 第 1 步：准备专有对象存储与服务凭据

在 `.env` 中生成独立管理凭据与票据签名密钥，并配置转写专用对象存储（转写桶使用内置 MinIO，`DALTON_ASR_STORAGE_ENDPOINT_URL` 留空或填 `http://minio:9000`）：

```bash
# 生成独立管理凭据与票据签名密钥
openssl rand -hex 32  # 填入 DALTON_TRANSCRIPTION_TOKEN
openssl rand -hex 32  # 填入 DALTON_TRANSCRIPTION_TICKET_SECRET
```

在 `.env` 中写入以下配置（按实际 MinIO 凭据与 Whisper 服务地址填写）：

```dotenv
DALTON_TRANSCRIPTION_ENABLED=1
DALTON_TRANSCRIPTION_SERVICE_URL=http://transcription:8965
DALTON_TRANSCRIPTION_TOKEN=<随机32字节十六进制>
DALTON_TRANSCRIPTION_TICKET_SECRET=<随机32字节十六进制>

# 转写专用对象存储（私有桶，使用内置 MinIO，凭据与 MINIO_ROOT_USER / MINIO_ROOT_PASSWORD 一致）
DALTON_ASR_STORAGE_ENDPOINT_URL=http://minio:9000
# 对外签名地址（供 sandbox-net 中的沙箱直传分片，使用内置 MinIO 代理 http://minio-s3:9000；
# 兼容旧别名 DALTON_ASR_STORAGE_SIGNING_ENDPOINT_URL）
DALTON_TRANSCRIPTION_S3_PUBLIC_ENDPOINT=http://minio-s3:9000
DALTON_ASR_STORAGE_BUCKET_NAME=transcriptions
DALTON_ASR_STORAGE_ACCESS_KEY_ID=<对象存储 Access Key>
DALTON_ASR_STORAGE_SECRET_ACCESS_KEY=<对象存储 Secret Key>
DALTON_ASR_STORAGE_REGION=us-east-1
DALTON_ASR_STORAGE_ADDRESSING_STYLE=path

# OpenAI 兼容 Whisper 接口（可指向 OpenAI、自建 faster-whisper-server 或企业网关）
# 端点地址 DALTON_WHISPER_API_BASE_URL 写在服务器 .env；
# 其余 Whisper 参数（API Key、模型名、返回格式、免鉴权开关）可在网页「设置 → 团队管理 → 集成凭据 → 语音转写」保存，
# 由转写容器在启动时拉取；容器 .env 里写了的值优先（详见 §5.5）。
DALTON_WHISPER_API_BASE_URL=https://api.openai.com/v1
# 如需在服务器 .env 中固定密钥或模型，可取消下方注释并填写（优先于网页保存的值；官方 api.openai.com 留空时回退服务器 .env 的 OPENAI_API_KEY）
# DALTON_WHISPER_API_KEY=<Whisper API Key>
# DALTON_WHISPER_MODEL=whisper-1
```

> **Whisper 参数生效方式**：网页 **「设置 → 团队管理 → 集成凭据 → 语音转写」** 保存的 Whisper 参数，由 `transcription` 容器在启动时拉取；容器 `.env` 里写了的值优先。改完网页值后，按页面提示排空在途任务并重启 `transcription` 容器生效（详见 §5.5 末尾步骤）。OpenAI 回退密钥（`OPENAI_API_KEY`）及自定义端点 `DALTON_WHISPER_API_BASE_URL` 由转写容器从服务器 `.env` 读取，改动后执行 `docker compose ... up -d` 重建对应容器生效。

> **内置 MinIO 沙箱上传与安全边界**：核心版默认将 `minio` 隔离在 `core_internal` 内。启用 `--profile transcription` 复用内置 MinIO 时，可同时启动同属 `transcription` profile 的 `minio-s3` 代理容器（复用 `dalton-core-edge` 镜像中的 Caddy，按 `DALTON_TRANSCRIPTION_S3_PUBLIC_ENDPOINT=http://minio-s3:9000` 生成预签名上传地址）：
> - 仅向 `sandbox-net` 暴露 MinIO 的 S3 API 端口（`9000`），并原样透传请求 `Host` 头以匹配 S3v4 签名；
> - `minio` 容器本体、控制台端口（`9001`）以及 `postgres` / `redis` 继续隔离在 `core_internal` 网络，宿主机暴露端口保持原状；
> - 私有桶策略保持不变（仅允许持有效签名的请求访问，对象存储密钥仅保留在后端与转写服务内）；沙箱仅凭后端签发的单分片限长、15 分钟有效预签名 PUT 地址上传对应音频分片。

#### 第 2 步：初始化私有转写存储桶并启动服务

运行一次 `minio-init` 幂等创建私有桶 `transcriptions` 并清空匿名策略，先重建 `backend` 并确认就绪（使新 `.env` 中的转写开关与凭据端点生效），随后携带 `--profile transcription` 启动 `transcription` 与 `minio-s3` 服务：

```bash
cd /opt/dalton
# 1. 初始化私有转写存储桶
docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env run --rm minio-init

# 2. 先重建 backend（确保转写能力与内部凭据端点生效）
docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env up -d --no-deps backend

# 3. 确认 backend 健康检查成功后，再启动 transcription 与 minio-s3 服务
docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env exec -T backend \
  curl -fsS http://127.0.0.1:8000/health \
  && docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env --profile transcription up -d transcription minio-s3
```

#### 第 3 步：核验服务健康与能力状态

```bash
# 确认转写服务已持有排他锁且 ffmpeg / ffprobe 就绪
docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env --profile transcription exec -T transcription \
  curl -sf http://127.0.0.1:8965/healthz

# 使用已登录用户的访问令牌确认后端能力列表已包含 transcription
# （可通过浏览器登录后的会话令牌，或调用 POST /api/v1/dalton/auth/local/login 获取 access_token）
ACCESS_TOKEN='<已登录用户的访问令牌>'
docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env exec -T backend \
  curl -sf -H "Authorization: Bearer ${ACCESS_TOKEN}" http://127.0.0.1:8000/api/v1/dalton/capabilities
```

`healthz` 返回 `owner_lock_held: true`、`ffmpeg_available: true`、`ffprobe_available: true`，且能力列表中出现 `transcription` 即表示就绪。

### 5.5 网页管理部署级集成凭据与团队全局配置

在标准登录部署模式（`DALTON_AUTH_MODE=local`）完成首位管理员创建与模型配置后，管理员可直接前往 **「设置 → 团队管理 → 集成凭据」**（`/settings?tab=deploymentCredentials`，页面内提供 `/help/get-started/admin-integrations/` 图文指南）加密配置并测试以下部署级凭据与全局开关：

- **Google OAuth 2.0（开放授权协议）客户端凭据**：`DALTON_GOOGLE_OAUTH_CLIENT_ID` 与 `DALTON_GOOGLE_OAUTH_CLIENT_SECRET`。
  - **回调域名条件**：Google OAuth 2.0 Web 客户端要求由 `PUBLIC_APP_URL` 拼接生成的 Redirect URI（授权回调地址）为公网可达且具备 Public Suffix（公共顶级域名后缀，如 `.com`、`.cn`、`.org`）的 `https://` 地址，或 Google 允许的本机回环地址（`http://localhost` / `http://127.0.0.1` 配合 `DALTON_AUTH_MODE=local`）。企业内网部署如需启用 Google 连接器，可在企业公网主域名下分配内网解析子域（例如 `https://dalton.corp.example.com`）并搭配 `--tls-mode internal` 或 `--tls-mode custom`；使用裸局域网 IP 或 `.internal` 等私有后缀时，页面会展示具体原因横幅并置灰相关 Google 开关，模型对话与飞书自建应用照常可用。
- **飞书开放平台应用与事件验签凭据**：企业自建应用双键 `DALTON_FEISHU_APP_ID` / `DALTON_FEISHU_APP_SECRET` 以及事件订阅验签双键 `DALTON_FEISHU_ENCRYPT_KEY` / `DALTON_FEISHU_VERIFICATION_TOKEN`。
- **公开金融市场、搜索、代码沙箱、团队策略与外部扩展**：涵盖 `SEC_USER_AGENT`、`FMP_API_KEY`、五家搜索引擎密钥与 Firecrawl 轮换密钥池、`SANDBOX_PROVIDER` / `DAYTONA_API_KEY` / `E2B_API_KEY`、`BRAND_NAME` / `DALTON_TIMEZONE` / `DALTON_INVITE_EMAIL_DOMAIN` / 团队协作开关、插件市场与 APNs 移动推送。更新 `FMP_API_KEY` 或 `SEC_USER_AGENT` 后，可通过页面 **「管理计算机」** 入口新建工作区电脑，或对存量电脑执行 **「更改规格」** 重新创建以加载新密钥。
- **兜底模型、向量嵌入与语音转写（按开关与模型目录动态展开）**：
  - **部署级兜底 LLM（大语言模型）密钥**：按当前启用的模型目录自动列出活跃厂商密钥行，保存后立即热生效并支持官方端点连通性测试；日常团队对话推荐在「模型与供应商」配置共享密钥。
  - **对话语义归档与向量嵌入**：开启 `DALTON_CAP_CONVERSATION_ARCHIVE` 后即时展开 `DALTON_EMBEDDING_PROVIDER`、`DALTON_EMBEDDING_MODEL`、`DALTON_EMBEDDING_API_MODEL`、`DALTON_EMBEDDING_DIMENSIONS`、`DALTON_EMBEDDING_API_KEY`、`DALTON_EMBEDDING_TASK_TYPE_DOC`、`DALTON_EMBEDDING_TASK_TYPE_QUERY` 与 `DALTON_EMBED_MAX_CONCURRENCY`，支持同一事务提交保存；请保持提供商、模型与向量维度与既有向量索引一致，自定义根地址 `DALTON_EMBEDDING_BASE_URL` 保留在服务器 `.env`。
  - **语音转写（Whisper）**：在 `.env` 配妥转写对象存储与 `DALTON_TRANSCRIPTION_TOKEN` 后，可在网页 **「设置 → 团队管理 → 集成凭据 → 语音转写」** 维护 `DALTON_CAP_TRANSCRIPTION` 开关并保存、测试 Whisper 参数；转写容器在启动时拉取网页保存的值，容器 `.env` 里写了的值优先。改完网页值后按页面提示排空并重启 `transcription` 容器生效；端点 `DALTON_WHISPER_API_BASE_URL` 与 OpenAI 回退密钥 `OPENAI_API_KEY` 由转写容器从服务器 `.env` 读取，改动后重建容器生效（详见下方步骤）。

所有在网页保存的凭据与审计记录均保存在 PostgreSQL 主库（`deployment_settings`、`dalton_deployment_settings_meta` 与 `dalton_deployment_settings_audit`），随 `scripts/standalone/backup.sh` 与 `restore.sh` 一并备份与恢复（解密依赖原 `.env` 中的 `BYOK_ENCRYPTION_KEY`）。

#### 语音转写（Whisper）配置与更新生效路径

1. **维护 Whisper 参数**：在网页 **「设置 → 团队管理 → 集成凭据 → 语音转写」** 保存 `DALTON_WHISPER_API_KEY`、`DALTON_WHISPER_MODEL`、`DALTON_WHISPER_RESPONSE_FORMAT` 与 `DALTON_WHISPER_ALLOW_NO_AUTH`，由转写容器在启动时拉取；容器 `.env` 里写了的值优先。自定义端点 `DALTON_WHISPER_API_BASE_URL` 与官方 `api.openai.com` 回退密钥 `OPENAI_API_KEY` 由转写容器从服务器 `.env` 读取。
2. **排空在途任务**：修改网页值或服务器 `.env` 后，在 `transcription` 容器内携带容器环境变量 `DALTON_TRANSCRIPTION_TOKEN` 发起停止接单，并轮询确认 `ready_for_handoff` 为 `true` 且 `active_jobs` 归零。
3. **重启或重建转写容器**：改完网页保存的值后，按页面提示执行 `restart` 重启 `transcription` 容器拉取新值；修改服务器 `.env`（含 `DALTON_WHISPER_API_BASE_URL` 或 `OPENAI_API_KEY`）后，执行 `up -d --no-deps transcription` 重建容器注入新环境。

```bash
# 第 2 步（a）：在 transcription 容器内发起停止接单（携带 DALTON_TRANSCRIPTION_TOKEN）
docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env --profile transcription exec -T transcription \
  sh -c 'curl -sf -X POST -H "Authorization: Bearer ${DALTON_TRANSCRIPTION_TOKEN}" -H "Content-Type: application/json" -d "{\"drain\":true}" http://127.0.0.1:8965/transcriptions/drain'

# 第 2 步（b）：轮询停止接单状态，确认 ready_for_handoff=true 且 active_jobs=0
docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env --profile transcription exec -T transcription \
  sh -c 'curl -sf -H "Authorization: Bearer ${DALTON_TRANSCRIPTION_TOKEN}" http://127.0.0.1:8965/transcriptions/drain'

# 第 3 步（a）：修改网页保存的 Whisper 参数后，重启 transcription 容器以在启动时拉取新值
docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env --profile transcription restart transcription

# 第 3 步（b）：修改服务器 .env（如 DALTON_WHISPER_API_BASE_URL 或 OPENAI_API_KEY）后，重建 transcription 容器以注入新环境
docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env --profile transcription up -d --no-deps transcription
```

### 5.6 对象存储配置（内置主桶、纯内联与外部 S3 兼容主桶）

独立核心版通过 `.env` 中的标准 `STORAGE_*` 变量管理主存储，支持以下三种配置：

1. **内置 MinIO 双桶（默认）**：执行 `scripts/standalone/init.sh` 后自动启用内置 MinIO 主桶 `dalton-storage`（存放工作区文件、网盘、发布产物、备忘录、技能包与用户头像）与内置辅桶 `chat-uploads`（存放聊天大文件）。内置主桶凭据（`STORAGE_ACCESS_KEY_ID` / `STORAGE_SECRET_ACCESS_KEY`）由 `init.sh` 自动填写为 `.env` 中的 `MINIO_ROOT_USER` / `MINIO_ROOT_PASSWORD`（与聊天辅桶一致；老安装执行 `upgrade.sh` 时亦自动补齐空值），内置 MinIO 内存上限默认 `1g`（可用 `DALTON_MINIO_MEM_LIMIT` 调整）。
2. **保持全内联模式（首次启动前配置）**：在首次启动服务前将 `.env` 设为：
   ```dotenv
   STORAGE_PROVIDER=none
   ```
   随后启动服务，`minio-init` 仅初始化 `chat-uploads`，工作区文件写入 PostgreSQL `workspace_files` 内联列。
3. **外部 S3 兼容主桶 + 内置 MinIO 辅桶（首次启动前配置）**：支持将主桶指向外部 S3 兼容服务（AWS S3、Cloudflare R2、外部 MinIO 或阿里云 OSS 的 S3 兼容端点），辅桶 `chat-uploads`（以及启用转写时的辅桶）继续使用内置 `http://minio:9000`。先在外部平台建好独立私有主桶（桶名与 `chat-uploads` 区分，推荐开启桶版本控制并按需配置生命周期规则），再在 `.env` 中写入：
   ```dotenv
   STORAGE_PROVIDER=s3
   STORAGE_ENDPOINT_URL=https://s3.example.com
   STORAGE_BUCKET_NAME=dalton-prod-main
   STORAGE_ACCESS_KEY_ID=<外部主桶 Access Key>
   STORAGE_SECRET_ACCESS_KEY=<外部主桶 Secret Key>
   STORAGE_REGION=us-east-1
   # 云端 S3 / R2 通常填 virtual，外部 MinIO 通常填 path
   STORAGE_ADDRESSING_STYLE=virtual
   # 可选：多人或环境共用外部桶时用相对路径前缀隔离，例如 staging/
   STORAGE_KEY_PREFIX=staging/
   ```
   以上示例适用于首次启动前配置外部主桶或 `STORAGE_KEY_PREFIX`。全新实例写完后按上文安装步骤正常启动全栈；实例已在运行但还没有业务数据时，运行一次 `minio-init`（仅初始化内置辅桶并跳过外部主桶）并重建 `backend` 与 `edge`：
   ```bash
   docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env run --rm minio-init
   docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env up -d --no-deps backend edge
   ```
   已有数据的实例如需更换外部主桶或修改 `STORAGE_KEY_PREFIX`，先停写、迁移对象并核对能读出，再切换配置并重建 `backend` 与 `edge`。

> **停用已有数据的主桶前核验**：主桶写入过对象后，如需切回 `STORAGE_PROVIDER=none`，先停写并在 `backend` 容器内依次执行回迁与核验，确认零主桶对象引用（退出码 `0`）后再改 `.env` 并重建 `backend`：
> ```bash
> # 1. 将主桶中的工作区文件回迁至 PostgreSQL 内联列
> docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env exec -T backend \
>   uv run --no-sync python scripts/ops/backfill_workspace_file_blobs.py --reverse --apply
>
> # 2. 核验确认零主桶对象引用（退出码 0）
> docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env exec -T backend \
>   uv run --no-sync python -m src.dalton.storage_refs check --strict
> ```

---

## 6. 备份、恢复与平滑升级

> **适用范围（外部数据库说明）**：`backup.sh`、`restore.sh` 与 `upgrade.sh` 仅管理 Compose 编排的 `postgres` 容器（`.env` 中 `DB_HOST=postgres`）。如果部署接入了外部 PostgreSQL 实例，请直接使用 `pg_dump` / `pg_restore` 自行备份与恢复数据库；自行 `pg_restore` 并完成数据库迁移后、启动 `backend` 前，请使用 `psql -v ON_ERROR_STOP=1 -f scripts/dalton/sql/personal_integrations_restore_reset.sql` 执行同一份前置清空 SQL，清空恢复库中的个人集成令牌与临时授权状态并将既有连接置为待重新授权。

### 6.1 正式备份（在线执行）

`scripts/standalone/backup.sh` 在服务在线运行时基于「先导出数据库快照、后列对象版本」的一致性切面协议完成以下归档，并执行 `pg_restore --list` 校验、流式对象打包、全消费者引用对账与 `SHA256SUMS`（安全散列算法 256 位校验清单）生成：

1. PostgreSQL 逻辑备份 `postgres.dump`（单一事务快照，包含上游与 Dalton 两条迁移链，以及 `workspace_files` 元数据与对象指针；在 `STORAGE_PROVIDER=none` 模式下包含内联文件内容）；
2. 对象存储归档 `minio-objects.tar.gz`（默认同时归档内置主桶 `dalton-storage` 中的工作区文件/网盘/产物/技能/头像与内置辅桶 `chat-uploads` 中的聊天附件；采用「外部 S3 兼容主桶 + 内置 MinIO 辅桶」拓扑时，分别按两端凭据与前缀归档两桶对象。流式读写并计算逐对象 SHA-256，保留 `ContentType` 与 `targets` 元数据；外部主桶开启版本控制时按切面固定 `VersionId` 拉取，未开启版本控制时在持有 GC 咨询锁期间完成拉取并输出告警）；
3. 每次备份都包含 `asr-jobs.tar.gz`（打包转写作业卷中的终态作业和已有的用量日志 `asr_usage.jsonl`，两者都没有时为空）。恢复时：目标定义了转写服务，归档解压到转写卷后继续启动；目标没有转写服务，归档为空则跳过，归档有内容则中止启动；归档损坏时两种目标都会中止启动；
4. Caddy 证书与内部 CA 数据归档 `caddy-data.tar.gz`；
5. `.env` 密钥文件：传入 `--env-passphrase-file` 时使用 OpenSSL AES-256-CBC + PBKDF2（参数写入 `manifest.json`，整体完整性由 `SHA256SUMS` 校验）加密生成 `env.enc`。

> **备份前准备与一致性保障**：
> - **先同步工作区文件再执行备份**：确认活跃对话轮次结束后，在工作区右侧文件面板点击「同步文件」（启用默认主桶 `dalton-storage` 后，256 MiB 以内的工作区文件自动存入对象存储并随 `backup.sh` 统一归档；使用 `STORAGE_PROVIDER=none` 全内联模式时，100 MiB 以内的文件随 `postgres.dump` 归档），随后运行 `scripts/standalone/backup.sh`。
> - **一致性切面与全消费者对账**：`backup.sh` 持有 GC 会话咨询锁并导出单一 `REPEATABLE READ` 数据库快照，按快照核对全部已提交消费者（工作区文件、网盘、产物、备忘录、技能包、组件、头像、回复图片、对话附件、聊天上传与转写作业）的对象引用；归档齐备且对账通过后才原子发布备份目录。对于备份瞬间处于 `uploading` / `completing` 的未完成上传，备份跳过并在恢复后自动收敛状态。
> - **私钥保护**：`caddy-data.tar.gz` 包含 Caddy 的 TLS 私钥与内部 CA 私钥，同步至异地备份存储时对整个备份目录采取加密与最小权限控制。使用 `custom` 模式时，单独备份 `DALTON_TLS_CERT_DIR`。

#### 准备执行账号、口令文件与备份目录（统一部署身份）

所有备份命令与定时任务均使用同一个部署账号（以下以当前已加入 `docker` 组的 `$USER` 为例）执行。先由 `sudo` 创建目录并赋权给该部署账号：

```bash
sudo mkdir -p /etc/dalton /var/backups/dalton /var/log/dalton
sudo chown "$USER:$USER" /etc/dalton /var/backups/dalton /var/log/dalton
chmod 700 /etc/dalton /var/backups/dalton
chmod 750 /var/log/dalton

# 以部署账号生成加密口令文件（权限 0600）
openssl rand -base64 32 > /etc/dalton/backup.pass
chmod 600 /etc/dalton/backup.pass
# 将 /etc/dalton/backup.pass 的副本单独存入公司密码管理器
```

#### 执行一次完整备份

```bash
cd /opt/dalton
bash scripts/standalone/backup.sh \
  --output-dir /var/backups/dalton \
  --retain 14 \
  --env-passphrase-file /etc/dalton/backup.pass
```

常用参数：
- `--output-dir <目录>`：备份父目录，每次发布加锁生成 `dalton-backup-YYYYMMDD-HHMMSSZ-<随机后缀>` 子目录（默认 `<部署目录>/backups`）；
- `--retain <N>`：成功校验后保留当前实例最近 N 份有效备份（默认 `7`，`0` 表示全部保留，上限 `3650`）；
- `--env-passphrase-file <文件>`：对 `.env` 加密生成 `env.enc`（也可通过环境变量 `DALTON_BACKUP_PASSPHRASE_FILE` 指定）；
- `--project-name <项目名>`：显式指定 Docker Compose 项目名（优先级高于 `.env` 中的 `COMPOSE_PROJECT_NAME` 与部署目录名）。

#### 配置每日定时自动备份（cron，使用同一部署账号）

以同一部署账号编辑定时任务：

```bash
crontab -e
```

加入如下任务（每天凌晨 02:30 执行，并配合异地同步任务将 `/var/backups/dalton` 加密转存至异地存储）：

```cron
30 2 * * * cd /opt/dalton && /usr/bin/env bash scripts/standalone/backup.sh --output-dir /var/backups/dalton --retain 14 --env-passphrase-file /etc/dalton/backup.pass >> /var/log/dalton/backup.log 2>&1
```

### 6.2 正式恢复（仅支持空目标实例）

v1 的 `scripts/standalone/restore.sh` **只恢复到空的目标实例**（不提供原地替换已有数据的路径）：
1. 校验备份目录内的 `SHA256SUMS`、`manifest.json` 与对象归档清单；
2. 准备目标 `.env`（**只读文件内容，不读 shell 环境变量**；解密 `env.enc` 产生的临时文件统一使用 `.env.tmp-*` 前缀，便于下次运行自动清理；传入 `--replace-env` 时对 `COMPOSE_PROJECT_NAME` 做**逐字比较**）：在读取或检查 `.env` 之前先按部署目录真实路径取得目录锁 `/tmp/dalton-restore-dir-<hash>.lock`，随后再取得项目锁 `/tmp/dalton-<项目名>.restore.lock`（固定顺序：先目录锁、后项目锁；优先使用 `flock`，无 `flock` 时退化为 `mkdir` 原子锁；如遇异常中断残留锁，确认无并发恢复后手动删除），清理上次异常中断残留的 `.env.tmp-*`，校验外部库拦截、数据库标识符与 Compose 文件。从 `env.enc` 恢复时，在任何依赖 Compose 配置的预检开始之前，脚本会先将原 `.env`（若存在）备份成 `.env.pre-restore-<时间戳>`（`.env` 是普通文件时备份权限为 `600`；`.env` 是符号链接时，备份保留链接本身，权限由链接指向的文件决定），再用 `mv` 原子放入解密后的 `.env`（权限 `600`），后续所有预检、存储配置比对、写入与启动均使用与日常部署完全一致的 `docker compose` 参数。随后在写入任何数据之前通过 `docker compose -p <项目名> -f <文件>... --env-file <.env> config --format json` 取出 `backend` 服务**实际生效**的环境变量（以 `compose config` 的结果为准），校验存储拓扑（全内置 MinIO，或外部 S3 兼容主桶 + 内置 MinIO 辅桶且主辅桶不同名；`--skip-minio` 仅在 `backend` 实际未配置任何对象存储时允许使用）以及备份清单与 `backend` 实际配置在聊天上传、ASR、主存储的**桶名、端点和键前缀一致性**（旧版无主桶的全内联备份可直接恢复到新版默认启用 `dalton-storage` 的实例，恢复后既有内联文件照常可读、后续新写入进主桶；若需继续纯内联，恢复前在 `.env` 设 `STORAGE_PROVIDER=none`）；
3. 检查**目标 PostgreSQL 实例**与对象存储均为空：使用目标/备份 `.env` 中的超级用户凭据经 TCP 连接 PostgreSQL，通过 `pg_database` 列出全部非模板库（排除 `template0`、`template1`，包含 `postgres` 库在内），逐库检查非系统 schema 下 `pg_class` 全部关系及 `pg_proc` / `pg_type` 用户定义函数与类型：仅应用库（`DB_NAME`）非空时拒绝并指向下方“在已有实例上覆盖恢复”步骤；应用库以外的数据库存在数据时，脚本列出库名并提示先自行备份再清空实例。对象存储空目标检查按拓扑区分：**内置 MinIO** 要求整实例零对象（允许 `minio-init` 刚创建的空桶）；**外部 S3 兼容主桶**要求目标桶已提前建好，且当前 `STORAGE_KEY_PREFIX` 前缀下为空（前缀留空时要求桶根为空；同账号其他桶以及同桶内其他前缀的对象保持原样）。同时用 `pg_restore --list` 校验备份文件。在第一次向数据库或对象存储写入数据之前的任何一步失败，`trap` 自动把 `.env.pre-restore-<时间戳>` 换回 `.env`（原无 `.env` 则删除新写入的 `.env`）；开始写入数据后再失败时保留当前 `.env` 并输出原 `.env` 备份路径供人工按手册处理；恢复成功后保留 `.env.pre-restore-<时间戳>` 并在结尾输出路径，确认无误后自行删除；
4. 调用所有 `docker compose` 命令时均显式指定 `-p <项目名> -f <文件>... --env-file <.env>`，并提前通过 `env -u` 清除 `.env` 与编排文件中引用的键（及 `COMPOSE_PROJECT_NAME`、`COMPOSE_FILE`、`COMPOSE_PROFILES`），防止 shell 环境变量覆盖 `.env`；
5. 按桶角色选用内置或外部 S3 客户端向原桶名流式写回对象（外部主桶写入前校验所有键均位于当前 `STORAGE_KEY_PREFIX` 前缀内），读回校验大小、SHA-256 与 `ContentType`；随后向正式数据库恢复 `postgres.dump`、执行 `migrate`、运行 `reconcile-restored-inflight-states` 收敛在途上传与转写任务，再调用 `python -m src.dalton.storage_refs reconcile --manifest ... --verify-target-buckets` 完成全消费者对象引用核验；
6. 若 `.env` 来自备份则重建 `edge` 镜像（除非传入 `--skip-edge-build`），恢复 Caddy `/data`，最后启动全套服务并执行健康探测与双链版本核验。

#### 空机恢复步骤

1. 在新服务器上解压对应（或更新）版本的发行包至 `/opt/dalton`，并将校验通过的备份目录拷入本机（例如 `/var/backups/dalton/dalton-backup-20260101-023000Z-a1b2c3`）。
2. 执行恢复（直接写进正式库与备份中的原桶名）：
   ```bash
   cd /opt/dalton

   # 方式 A：备份目录含 env.enc，传入口令文件解密并原子放入 .env（写入数据前失败会自动回滚）后恢复全部数据
   bash scripts/standalone/restore.sh \
     --backup-dir /var/backups/dalton/dalton-backup-20260101-023000Z-a1b2c3 \
     --env-passphrase-file /etc/dalton/backup.pass

   # 方式 B：提前将备份同期保存的原件 .env 放入 /opt/dalton/.env（权限 0600），再执行恢复
   bash scripts/standalone/restore.sh \
     --backup-dir /var/backups/dalton/dalton-backup-20260101-023000Z-a1b2c3
   ```
   > - 如果目标目录已有一份 `.env` 且目标实例为空，需要用备份内的 `env.enc` 替换该 `.env`，附加 `--replace-env`（要求新旧 `.env` 中的 `COMPOSE_PROJECT_NAME` 逐字一致；从 `env.enc` 恢复时，脚本会先把原 `.env` 备份成 `.env.pre-restore-<时间戳>`——`.env` 是普通文件时备份权限为 `600`，`.env` 是符号链接时备份保留链接本身、权限由链接指向的文件决定——再放入新 `.env`，写入数据前任何一步失败会自动换回原 `.env`，恢复成功后会保留该备份并输出路径，确认无误后自行删除）。
   > - 若使用已有 `.env` 而未用 `env.enc` 覆盖，请确认其中的对象存储桶名、键前缀与 `BYOK_ENCRYPTION_KEY` 均与备份同期原件一致（桶名或键前缀不一致会在写入前被直接拒绝，可先改 `.env` 让两者一致，或使用 `--replace-env`）。使用企业自有证书（`custom`）模式时，提前恢复 `DALTON_TLS_CERT_DIR` 并可附加 `--ca-file <企业CA.pem>`。
   > - 如需显式指定目标实例的 Docker Compose 项目名，可附加 `--project-name <项目名>`（优先级高于 `.env` 中的 `COMPOSE_PROJECT_NAME` 与部署目录名）。
3. 恢复完成后，提前构建代码沙箱镜像以消除首次对话等待：
   ```bash
   docker build -f Dockerfile.sandbox --build-arg INSTALL_AGENT_BROWSER=0 -t langalpha-sandbox:latest .
   ```

#### 在已有实例上覆盖恢复（含升级迁移后回滚）

> **危险操作警告**：下列第 3 步的 `docker compose -p "$PROJECT" ... down -v` **会永久删除目标项目的数据库、对象存储、缓存与证书卷中的所有当前数据**，且无法撤回。执行前**必须**先完成第 1–2 步，确认目标项目名无误、手里有一份校验通过且完整可用的备份，且实例里除应用库外没有需要保留的其他数据库！

如果需要用备份覆盖已有数据的实例（包括升级执行数据库迁移后需要回滚到升级前状态），请按以下人工步骤依次操作（以下以部署目录 `/opt/dalton`、备份目录 `/var/backups/dalton/dalton-backup-20260101-023000Z-a1b2c3` 为例；启用 HTTPS 时在所有 `docker compose` 命令中一并加上 `-f deploy/standalone/docker-compose.tls.yml`，IPv6 回环加上 `-f deploy/standalone/docker-compose.tls.ipv6.yml`）：

1. **先确定唯一的目标项目名 `PROJECT`**（后面所有检查数据库、列出卷、`down -v` 与恢复命令都必须使用这同一个 `$PROJECT`，切勿中途改用其他项目名）：

   这里填的就是 `upgrade.sh` / `restore.sh` 输出里显示的那个项目名（例如 `label=com.docker.compose.project=<项目名>` 或 `docker compose -p <项目名>` 中的值；若未显式传入 `--project-name`，对应 `.env` 里转小写后的 `COMPOSE_PROJECT_NAME`，`.env` 未设置时由部署目录名推导）：
   ```bash
   cd /opt/dalton
   PROJECT=<项目名>
   test -n "$PROJECT"
   echo "目标项目名: ${PROJECT}"
   ```

2. **确认有一份校验通过的备份，并检查实例里应用库以外的数据库有没有用户对象**：检查 `backup.sh` 输出中是否包含 PostgreSQL、MinIO、Caddy 的 `OK: ... verified` 校验结果与 `== Backup Complete ==`，并在备份目录中重新核验 `SHA256SUMS`：
   ```bash
   cd /var/backups/dalton/dalton-backup-20260101-023000Z-a1b2c3
   sha256sum -c SHA256SUMS
   cat manifest.json
   ```
   确认全部文件返回 `OK`、`postgres.dump` 与 `minio-objects.tar.gz` 完整存在，且同期 `.env`（或 `env.enc` 与口令文件）可用；若打算保留当前 `.env`，请先核对 `manifest.json` 里的桶名、端点与键前缀是否与实际生效的 `backend` 配置一致。

   **执行 `down -v` 之前，逐个检查该实例所有非模板库中是否存在用户对象**（`backup.sh` 只备份 `.env` 里的 `DB_NAME`，而 `down -v` 会删除整个 PostgreSQL 数据卷；下面循环会输出每个非模板库的用户对象数量，若除应用库 `DB_NAME` 之外还有任意库的结果大于 0，说明该库里有数据，请先自行备份并确认不再需要）：
   ```bash
   cd /opt/dalton
   # 若修改过 DB_USER，请将下方 DB_USER 替换为 .env 中的超级用户名
   DB_USER=postgres
   (
     set -eu
     if ! dbs_raw="$(docker compose -p "$PROJECT" -f docker-compose.yml -f docker-compose.core.yml --env-file .env exec -T postgres \
       psql -U "$DB_USER" -d template1 -Atqc \
       "SELECT datname FROM pg_database WHERE NOT datistemplate AND datname NOT IN ('template0','template1') ORDER BY datname;")"; then
       printf 'ERROR: 数据库列表检查失败，先不要删除卷\n' >&2
       exit 1
     fi
     dbs="$(printf '%s\n' "$dbs_raw" | tr -d '\r')"
     if [ -z "$dbs" ]; then
       printf 'ERROR: 未查到任何非模板数据库，检查失败，先不要删除卷\n' >&2
       exit 1
     fi
     while IFS= read -r db; do
       [ -z "$db" ] && continue
       if ! cnt_raw="$(docker compose -p "$PROJECT" -f docker-compose.yml -f docker-compose.core.yml --env-file .env exec -T postgres \
         psql -U "$DB_USER" -d "$db" -Atqc \
         "SELECT (SELECT count(*) FROM pg_class WHERE relnamespace NOT IN (SELECT oid FROM pg_namespace WHERE nspname IN ('pg_catalog','information_schema') OR nspname LIKE 'pg_toast%' OR nspname LIKE 'pg_temp%')) + (SELECT count(*) FROM pg_proc WHERE pronamespace NOT IN (SELECT oid FROM pg_namespace WHERE nspname IN ('pg_catalog','information_schema') OR nspname LIKE 'pg_toast%' OR nspname LIKE 'pg_temp%')) + (SELECT count(*) FROM pg_type WHERE typnamespace NOT IN (SELECT oid FROM pg_namespace WHERE nspname IN ('pg_catalog','information_schema') OR nspname LIKE 'pg_toast%' OR nspname LIKE 'pg_temp%'));" </dev/null)"; then
         printf 'ERROR: 数据库 %s 检查失败，先不要删除卷\n' "$db" >&2
         exit 1
       fi
       cnt="${cnt_raw%$'\r'}"
       case "$cnt" in
         ''|*[!0123456789]*)
           printf 'ERROR: 数据库 %s 检查失败，先不要删除卷（输出非纯数字: %s）\n' "$db" "$cnt" >&2
           exit 1
           ;;
       esac
       printf '%s\tuser_objects=%s\n' "$db" "$cnt"
     done <<EOF
   $dbs
   EOF
   )
   ```

3. **列出项目 `"$PROJECT"` 下的完整卷清单并人工确认后，执行 `down -v` 删除本项目的卷**（仅删除当前项目的容器与数据卷，保留 `/opt/dalton/.env` 与发行文件）：
   ```bash
   cd /opt/dalton

   # 按项目标签列出完整卷清单（包含已移除容器残留的数据卷），请逐项人工确认
   docker volume ls --filter "label=com.docker.compose.project=${PROJECT}"
   ```
   **请仔细核对上面输出的完整卷清单**，确认每一个卷均属于当前要重置的项目 `"$PROJECT"` 且第 2 步备份与数据库检查均已通过，然后显式指定 `-p "$PROJECT"` 与 `.env` 删除容器与卷：
   ```bash
   # 回环 HTTP 模式（启用 HTTPS 时额外加上 -f deploy/standalone/docker-compose.tls.yml）
   docker compose -p "$PROJECT" -f docker-compose.yml -f docker-compose.core.yml --env-file .env down -v
   ```
   若实例接入了外部 S3 兼容主桶，在执行 `down -v` 清理本机卷之后，同步清空外部主桶对应前缀下的对象，再继续第 4 步。清理前先核对清理用的端点、桶名、前缀与第 4 步最终恢复用的一致（传入 `--replace-env` 时，以备份 `env.enc` 中最终生效的配置为准），并确认清理范围已有备份；空前缀表示清理整桶，填写前缀时保留同桶其他前缀与同账号其他桶的对象。

4. **使用 `restore.sh`（显式指定 `--project-name "$PROJECT"`）恢复到这个空实例**：
   ```bash
   cd /opt/dalton

   # 使用当前目录保留的 .env 恢复数据
   bash scripts/standalone/restore.sh \
     --project-name "$PROJECT" \
     --backup-dir /var/backups/dalton/dalton-backup-20260101-023000Z-a1b2c3

   # 如需同时用备份中的 env.enc 替换当前 .env，附加 --env-passphrase-file 与 --replace-env
   # bash scripts/standalone/restore.sh \
   #   --project-name "$PROJECT" \
   #   --backup-dir /var/backups/dalton/dalton-backup-20260101-023000Z-a1b2c3 \
   #   --env-passphrase-file /etc/dalton/backup.pass \
   #   --replace-env
   ```

#### 恢复中途失败的处理

如果 `restore.sh` 在**开始写入对象存储或数据库之后**的任何一步失败（例如对象上传中断、`pg_restore` / `migrate` 报错、DB 对象引用核对发现缺失、容器启动或健康探测失败），目标实例会处于**半成品**状态——此时脚本**不会**自动换回 `.env`（避免配置与已写入数据不一致），会在错误输出中写明原 `.env` 备份路径 `.env.pre-restore-<时间戳>`（若是从 `env.enc` 替换已有 `.env`），且直接重跑 `restore.sh` 会被空实例守卫拒绝。

**备份目录本身只读、完全不受影响。** 请直接按上方 §6.2「在已有实例上覆盖恢复」的第 1 步与第 3–4 步处理（沿用同一个 `PROJECT=<项目名>`）：
1. 用 `docker volume ls --filter "label=com.docker.compose.project=${PROJECT}"` 确认本项目的完整卷清单；
2. 执行 `docker compose -p "$PROJECT" -f <文件>... --env-file .env down -v` 清理半成品实例；
3. 排查并修正导致上次失败的原因后，重新运行 `restore.sh --project-name "$PROJECT" ...` 完成恢复。

#### 恢复后的确认方法

1. 检查容器状态与桶配置（沿用同一个 `PROJECT=<项目名>`，启用 HTTPS 时加上 `-f deploy/standalone/docker-compose.tls.yml`）：
   ```bash
   cd /opt/dalton
   docker compose -p "$PROJECT" -f docker-compose.yml -f docker-compose.core.yml --env-file .env ps
   grep -E '^(STORAGE_PROVIDER|STORAGE_BUCKET_NAME|STORAGE_KEY_PREFIX|DALTON_CHAT_UPLOAD_STORAGE_BUCKET_NAME)=' .env
   ```
2. 打开 Web UI，确认历史工作区、对话线程回放与既有上传文件均可正常打开与下载，并尝试上传一个新文件验证对象存储可写。

### 6.2.1 PostgreSQL 18 增量物理备份与快速数据库恢复（可选）

> **清晰定位**：本节的增量物理备份（`pg_incremental_backup.sh` / `pg_incremental_restore.sh`）**仅包含 PostgreSQL 数据库**，用于部署或升级前的分钟级还原点与快速数据库恢复；**整机灾难恢复**以 §6.1–§6.2 的「数据库 + 对象存储」一致性备份集（`backup.sh` / `restore.sh`，每日定时照常运行）为准。

#### 1. 开启 PostgreSQL 18 增量物理备份（零停机）

1. 在线开启 `summarize_wal` 并设置 14 天摘要保留窗口（每条 `ALTER SYSTEM` 单独一个 `-c`），核对 `pg_available_wal_summaries()` 非空（如刚开启时 `summary_count` 为 `0`，执行一次 `SELECT pg_switch_wal();` 等待数秒后复查至 `summary_count >= 1`）：
   ```bash
   cd /opt/dalton
   PROJECT_NAME="$(bash -c 'source scripts/standalone/_compose_env.sh && standalone_read_env_file_var .env COMPOSE_PROJECT_NAME ""')"
   docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env exec postgres \
     psql -U postgres -d postgres \
     -c "ALTER SYSTEM SET summarize_wal = on" \
     -c "ALTER SYSTEM SET wal_summary_keep_time = '14d'" \
     -c "SELECT pg_reload_conf()"
   docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env exec postgres \
     psql -U postgres -d postgres \
     -c "SELECT count(*) AS summary_count, min(start_lsn), max(end_lsn) FROM pg_available_wal_summaries();"
   ```
2. 确认 `summary_count >= 1` 后执行首份全量物理备份（默认写入 `/opt/dalton/backups/pg-base`，可通过 `DALTON_PG_BASE_BACKUP_DIR` 或 `--backup-dir` 指定绝对路径）：
   ```bash
   bash scripts/standalone/pg_incremental_backup.sh --work-dir /opt/dalton --full --tag init
   ```

#### 2. 配置每日定时与部署前手动增量

1. 在 `crontab -e` 中加入每日任务（与 `02:30` 的 `backup.sh` 错开；每个 ISO 自然周首次运行自动做全量，其余日子基于上一份 `backup_manifest` 做增量，经 `pg_verifybackup` 校验通过后发布，默认保留 2 份全量及所属增量，每次先清理已过期旧链再按预估大小 × 1.2 核验空间）：
   ```cron
   30 4 * * * cd /opt/dalton && /usr/bin/env bash scripts/standalone/pg_incremental_backup.sh --work-dir /opt/dalton >> /var/log/dalton/pg-basebackup.log 2>&1
   ```
2. 升级或变更前手动做一次增量留点：
   ```bash
   bash scripts/standalone/pg_incremental_backup.sh --work-dir /opt/dalton --incremental --tag deploy
   ```

#### 3. 快速数据库恢复与演练

恢复脚本先完成全部只读安全校验（保护本机所有运行中的 PostgreSQL 容器与当前 Compose 项目的挂载），随后在配置的隔离恢复根（默认 `/opt/dalton/backups/pg-restore`，可通过环境变量 `DALTON_PG_BASE_RESTORE_DIR` 配置）下新建唯一子目录，使用 `pg_combinebackup` 合成整条链并以绑定挂载启动全新的临时容器，打印主要表行数：

```bash
# 恢复到最新校验通过的备份并在核对行数后自动清理本次临时容器与合成目录
bash scripts/standalone/pg_incremental_restore.sh --work-dir /opt/dalton --cleanup

# 恢复到指定历史增量点并保留临时容器以便人工 SQL 核查（结束后按输出末尾的 Cleanup 命令清理）
bash scripts/standalone/pg_incremental_restore.sh --work-dir /opt/dalton --target incr-20261201-043000Z
```

更多细节（保留策略、断链与缺失 WAL 摘要自动回退、安全边界）见 `docs/dalton/features/pg-incremental-backup.md`。

### 6.3 平滑升级与回滚

`scripts/standalone/upgrade.sh` 按以下安全顺序执行原地升级：

1. 先在临时目录解压并校验新版本发行包（不修改部署目录）；
2. 调用**旧版** `scripts/standalone/backup.sh` 完成全量在线备份（若从早期 Batch 1 / `#480` 首次升级且旧目录尚无 `backup.sh`，则自动调用新发行包内的 `backup.sh` 备份旧栈）；
3. 为旧版 `backend`、`edge`、`crawler` 镜像打上 `pre-upgrade-<时间戳>` 标签，并将旧版发行文件与原始 `.env`（权限 `0600`）快照保存到 `.upgrade-backup/<时间戳>/`；
4. 替换部署目录中的发行文件（保留 `.env`、`backups/`、`.upgrade-backup/`、`.restore-backup/`、`deploy/standalone/certs/` 与 `deploy/standalone/extra/`），按需释放带 `# generated-by: dalton-init-default` 标记（或经 `--unlock-web-settings` 显式指定）的 4 项网页可管默认项并提前保存 `0600` 权限备份 `.upgrade-backup/.env.pre-unlock-<时间戳>`，自动补齐缺失令牌与内置主桶空凭据（改名前的旧配置键原样保留，结束时提示如何改名），构建新镜像、执行 `migrate` 与 `minio-init`（从旧版全内联核心安装升级时，自动以 `MINIO_ROOT_*` 创建并配置默认主桶 `dalton-storage`，历史内联文件照常可读，后续新写入自动进入主桶）、滚动替换 `backend`（等待 `/health` 通过）、`crawler` 与 `edge`，最后执行一次普通 `docker compose -p <项目名> -f <文件>... --env-file .env up -d` 收敛全部服务，并完成健康探测与双链版本核验。

#### 从 `#480`（Batch 1）首次升级与 Redis 7.4 → Valkey 8 卷迁移

Batch 1（`#480`）的旧部署目录中**尚未包含** `scripts/standalone/backup.sh` 与 `scripts/standalone/upgrade.sh`，因此首次升级时必须**先解压新包，再在新包目录里运行 `scripts/standalone/upgrade.sh --work-dir <旧目录> --release-dir <新包目录>`**。

此外，Batch 1（`#480`）使用 `redis:7-alpine`（Redis 7.4，写出 **RDB v12** 快照格式），本版本起 `redis` 服务已切换为 **Valkey 8**（BSD-3-Clause 协议，仅兼容至 Redis 7.2 / **RDB v11**）。**Valkey 8 无法直接读取 Redis 7.4 写出的 `dump.rdb` 文件**（启动会报 `Can't handle RDB format version 12`）。在 Dalton 独立核心版中，Redis 仅存放瞬态缓存、SSE 流重连缓冲与限流计数，所有权威业务数据均持久化在 PostgreSQL 与 MinIO 中。

按以下顺序直接照抄执行从 `#480` 首次升级（以下以旧目录 `/opt/dalton`、新包解压目录 `/tmp/dalton-core-new` 为例）：

```bash
# 1. 先解压新版本发行包到临时目录
mkdir -p /tmp/dalton-core-new
tar -xzf /tmp/dalton-core-<new-version>.tar.gz --strip-components=1 -C /tmp/dalton-core-new

# 2. 使用新包里的 backup.sh 对旧目录执行升级前完整备份（PostgreSQL + MinIO + Caddy + .env）
cd /tmp/dalton-core-new
bash scripts/standalone/backup.sh \
  --work-dir /opt/dalton \
  --output-dir /var/backups/dalton \
  --env-passphrase-file /etc/dalton/backup.pass

# 3. 从 .env 读取旧项目名，获取旧项目 redis 容器挂载的 /data 卷名，停机归档并校验成功后，再删除该卷
cd /opt/dalton
PROJECT_NAME="$(python3 -c 'import re; m=[re.match(r"^\s*(?:export\s+)?COMPOSE_PROJECT_NAME\s*[=:]\s*[\"'"'"']?([^\"'"'"'#\s]+)", l) for l in open(".env")]; vals=[x.group(1) for x in m if x]; print(vals[-1] if vals else "")')"
PROJECT_NAME="${PROJECT_NAME:-$(basename "$PWD" | tr '[:upper:]' '[:lower:]' | sed -E 's/[^a-z0-9_-]+/-/g')}"
REDIS_CID="$(docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env ps -aq redis | head -n 1)"
REDIS_VOL="$(docker inspect --format '{{range .Mounts}}{{if and (eq .Type "volume") (eq .Destination "/data")}}{{.Name}}{{end}}{{end}}' "$REDIS_CID")"
REDIS_IMAGE="$(docker inspect --format '{{.Config.Image}}' "$REDIS_CID")"
echo "旧项目 (${PROJECT_NAME}) Redis 卷名: ${REDIS_VOL}"

REDIS_ARCHIVE="/var/backups/dalton/redis-pre-valkey-$(date -u +%Y%m%d-%H%M%SZ).tar.gz"
test -n "$REDIS_CID" && test -n "$REDIS_VOL" && \
  docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env stop redis && \
  docker run --rm -v "${REDIS_VOL}:/data:ro" --entrypoint /bin/sh "$REDIS_IMAGE" -c 'tar -czf - -C /data .' > "$REDIS_ARCHIVE" && \
  chmod 600 "$REDIS_ARCHIVE" && \
  test -s "$REDIS_ARCHIVE" && \
  tar -tzf "$REDIS_ARCHIVE" >/dev/null && \
  docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env rm -f redis && \
  docker volume rm "$REDIS_VOL"

# 4. 在新包目录里运行 upgrade.sh 完成升级（Valkey 8 会自动创建全新的 RDB v11 数据卷）
cd /tmp/dalton-core-new
bash scripts/standalone/upgrade.sh \
  --work-dir /opt/dalton \
  --release-dir /tmp/dalton-core-new \
  --backup-dir /var/backups/dalton \
  --env-passphrase-file /etc/dalton/backup.pass
```

> 若您在同一个 Redis 实例中额外存放了自定义持久键且需要保留，切勿直接拷贝 `dump.rdb`，请在停机前使用逻辑迁移工具（如 `RedisShake` 或客户端 `SCAN` 导出后导入新 Valkey 8 实例）完成数据迁移。

执行常规升级时，先将新版本发行包解包到临时目录，再从**解包后的新版** `scripts/standalone/upgrade.sh` 启动，并通过 `--work-dir` 指向现有部署目录（以确保执行新版的令牌补齐、旧配置名提示与快照回滚逻辑）：

```bash
# 1. 解压新版本发行包到临时目录
rm -rf /tmp/dalton-core-new && mkdir -p /tmp/dalton-core-new
tar -xzf /tmp/dalton-core-<new-version>.tar.gz --strip-components=1 -C /tmp/dalton-core-new

# 2. 从解包后的新版脚本启动升级，用 --work-dir 指向现有部署目录
cd /tmp/dalton-core-new
bash scripts/standalone/upgrade.sh \
  --work-dir /opt/dalton \
  --release-dir /tmp/dalton-core-new \
  --backup-dir /var/backups/dalton \
  --env-passphrase-file /etc/dalton/backup.pass

# 如需继续传入原压缩包（--release-tar），同样从解包后的新版脚本启动并指定 --work-dir：
bash /tmp/dalton-core-new/scripts/standalone/upgrade.sh \
  --work-dir /opt/dalton \
  --release-tar /tmp/dalton-core-<new-version>.tar.gz \
  --backup-dir /var/backups/dalton \
  --env-passphrase-file /etc/dalton/backup.pass
```

使用企业自有证书（`custom`）模式时，可附加 `--ca-file <企业CA.pem>` 完成升级后 HTTPS 探测。如需显式指定目标实例的 Docker Compose 项目名，可附加 `--project-name <项目名>`（优先级高于 `.env` 中的 `COMPOSE_PROJECT_NAME` 与部署目录名，并会透传给升级前调用的 `backup.sh`）。

#### 安装器默认项标记与 `--unlock-web-settings` 解锁用法

- **安装器默认项标记**：新装运行 `scripts/standalone/init.sh` 时，部分由安装器写入 `.env` 的默认项会在行尾标注 `# generated-by: dalton-init-default`；`SANDBOX_PROVIDER`、`BRAND_NAME`、`DALTON_TIMEZONE` 与回环默认 `DALTON_INVITE_EMAIL_DOMAIN` 由代码默认值承接并可在网页「集成凭据」直接修改。在集成凭据里保存 `BRAND_NAME` 可更新后端品牌；更新静态前端品牌时，用 `VITE_BRAND_NAME` 重建 `edge` 镜像。
- **默认升级行为**：执行 `upgrade.sh` 时，升级只自动释放带有 `# generated-by: dalton-init-default` 标记的这 4 项（`SANDBOX_PROVIDER`、`BRAND_NAME`、`VITE_BRAND_NAME`、`DALTON_TIMEZONE`），其他默认项、无标记的运维手工配置与全部既有 `DALTON_INVITE_EMAIL_DOMAIN` 均保持原样（确保既有本地账号邮箱解析保持一致）。若 `.env` 含有复杂语法，脚本会保持原文件并打印提示，供运维按需手工调整。
- **显式解锁历史 `.env` 项（`--unlock-web-settings`）**：从历史版本升级且希望解除 `.env` 中 `SANDBOX_PROVIDER`、`BRAND_NAME`、`VITE_BRAND_NAME`、`DALTON_TIMEZONE` 锁定时（在集成凭据里保存 `BRAND_NAME` 可更新后端品牌；更新静态前端品牌时，用 `VITE_BRAND_NAME` 重建 `edge` 镜像），在升级命令中附加 `--unlock-web-settings`：
  ```bash
  cd /tmp/dalton-core-new
  bash scripts/standalone/upgrade.sh \
    --work-dir /opt/dalton \
    --release-dir /tmp/dalton-core-new \
    --backup-dir /var/backups/dalton \
    --env-passphrase-file /etc/dalton/backup.pass \
    --unlock-web-settings
  ```
- **改写前自动备份与失败自动还原**：只要本次升级释放或解锁了上述条目，脚本在改写 `.env` 之前会先写入 `0600` 权限的完整备份 `<部署目录>/.upgrade-backup/.env.pre-unlock-<时间戳>`。`.env` 一旦被改写，之后任意步骤（含迁移前的镜像构建阶段）发生失败退出时，脚本都会自动从该 `0600` 备份逐字节还原 `.env`。

> **研究总监设置工具（归档与栅栏）发布说明**：核心安装不含渠道网关容器，经 `scripts/standalone/upgrade.sh` 一并更新 `backend` 与 `edge`（前端静态资源）即可完成发布，无新增数据库迁移；后端重启时启动钩子会自动将遗留在归档过渡态的电脑写回 `stopped`，并保留 `config.archiving` 栅栏直至提供商确认终态。若部署额外启用了渠道网关（`channel_gateway` 能力），请同步更新后端、前端与 `integrations/dalton-channel-gateway`。

#### 升级失败回滚与双链迁移条件

当任意步骤失败或升级后需主动回退时，脚本输出的所有回滚命令与 `docker compose` 命令均使用部署目录的**绝对路径**（下以 `<部署目录>`，例如 `/opt/dalton` 表示，避免操作者停留在 `/tmp/dalton-core-new` 等解包目录时因相对路径找错文件），并显式携带 `-p <项目名> -f <部署目录>/<文件>... --env-file <部署目录>/.env --project-directory <部署目录>`。请按**快照是否已创建、部署是否已被修改**以及**两条迁移链（上游 `alembic_version` 与 Dalton `alembic_version_dalton`）的实际执行结果**选择对应回滚路径：

- **快照尚未创建、部署尚未被修改（新包解压校验或升级前备份阶段失败）**：此时尚未生成 `<部署目录>/.upgrade-backup/<时间戳>/`，部署目录中的发行文件、`.env`、镜像标签与数据卷均保持原状，排查失败原因后直接重新执行升级命令即可；
- **快照已创建、迁移尚未开始（打标签与快照之后，在文件替换、`.env` 改写、镜像构建或停服排空阶段失败）**：两条迁移链尚未运行，数据库表结构与数据卷保持原状（保留现有数据卷以留住备份后的新写入）。按实际已变更项，使用部署目录绝对路径依次执行回滚（与脚本打印的回滚指引一致）：
  1. 若 `.env` 已被改写且快照已包含 `<部署目录>/.upgrade-backup/<时间戳>/.env`，先恢复原始 `.env`：`cp <部署目录>/.upgrade-backup/<时间戳>/.env <部署目录>/.env && chmod 600 <部署目录>/.env`；
  2. 若发行文件已被替换且快照目录 `<部署目录>/.upgrade-backup/<时间戳>/` 已创建，再用 `rsync -a --delete`（排除 `/.env`、`/backups`、`/.upgrade-backup`、`/.restore-backup`、`/ci-artifacts`、`/.git`、`/deploy/standalone/certs`、`/deploy/standalone/extra`）将 `<部署目录>/.upgrade-backup/<时间戳>/` 还原到 `<部署目录>/`；
  3. 若旧镜像已打上 `pre-upgrade-<时间戳>` 标签，通过 `docker tag` 恢复旧镜像标签，再用携带部署目录绝对路径参数的 `docker compose ... up -d` 重启服务；
- **快照已创建、部署已被修改且迁移之后失败或升级后回退（已确认至少一条迁移链版本已变化，即 `MIGRATION_STATE="migrated"`）**：
  - **情形 A：上游链已推进（含“上游迁移成功、Dalton 迁移如 `d049` 随后失败”的半程失败，或“两条迁移链均成功”）**：即使新版尚未产生业务写入，也须执行完整恢复（仅回退 Dalton 迁移会遗留上游已提交的表结构变更）：先执行 `cp <部署目录>/.upgrade-backup/<时间戳>/.env <部署目录>/.env && chmod 600 <部署目录>/.env` 从同一升级快照还原 `.env`，再使用 `rsync -a --delete`（带上述排除项）将 `<部署目录>/.upgrade-backup/<时间戳>/` 还原到 `<部署目录>/` 并恢复 `pre-upgrade-<时间戳>` 镜像标签，最后按上文 §6.2「在已有实例上覆盖恢复（含升级迁移后回滚）」的人工步骤执行全量备份恢复（先核验升级前备份，确认本项目卷清单后 `down -v`，再用 `bash <部署目录>/scripts/standalone/restore.sh --work-dir <部署目录> --skip-edge-build ...` 恢复到空实例）；
  - **情形 B：可明确确认上游链未变化（`alembic_version` 与升级前及旧版 head 完全一致）、仅推进了可逆 Dalton 迁移（如 `d046 -> d049`）且新版尚未产生业务写入**：停止 `channel-gateway`（若启用）、`backend`、`crawler` 后，先按需导出新增审计表，再在维护容器执行 `alembic -c src/dalton/alembic.ini downgrade d046`；核对双链版本与旧版完全一致后，依次执行 `cp <部署目录>/.upgrade-backup/<时间戳>/.env <部署目录>/.env && chmod 600 <部署目录>/.env` 从同一升级快照还原 `.env`，使用 `rsync -a --delete`（带上述排除项）将 `<部署目录>/.upgrade-backup/<时间戳>/` 还原到 `<部署目录>/`，通过 `docker tag <镜像>:pre-upgrade-<时间戳> <镜像>:local` 恢复旧镜像并执行 `docker compose ... up -d`，即可无损回到与升级前逐行一致的状态；若新版已产生业务写入，则按情形 A 依次以部署目录绝对路径还原 `.env`、旧发行文件与旧镜像后使用 `restore.sh` 从升级前备份恢复；
- **快照已创建、部署已被修改且迁移状态不确定（`migrate` 已启动后，迁移前或迁移后未能读到两条链的版本号，或者两条链版本号均未变化）**：由于部分上游迁移会在 `autocommit_block()` 前提交 DDL，版本号未变化仍可能存在表结构改动；仅当可明确确认本次升级无需运行任何上游迁移（`PRE_MIGRATE_UP` 已等于新包上游 `head`）、仅尝试执行了纯事务性 Dalton 迁移（如 `d049`）且失败后完整回滚、双链版本号与升级前完全一致时，直接依次以部署目录绝对路径从同一升级快照还原 `.env`（`cp <部署目录>/.upgrade-backup/<时间戳>/.env <部署目录>/.env && chmod 600 <部署目录>/.env`）、将 `<部署目录>/.upgrade-backup/<时间戳>/` 还原到 `<部署目录>/`、恢复 `pre-upgrade-<时间戳>` 镜像并重新 `up -d`；其余所有情况一律维持 `MIGRATION_STATE="unknown"`，先人工查询当前 `alembic_version` / `alembic_version_dalton` 及表结构并与升级前备份的 `manifest.json` 核对，确认表结构兼容时依次以绝对路径从同一升级快照还原 `.env`、旧发行文件与旧镜像并 `up -d`（若新版后端已经往主桶写过文件，回到旧版之前先停写，用新版 `backend` 执行 `uv run --no-sync python -m src.dalton.storage_refs check --strict --no-fail-fast`；存在主桶引用时，先按 §5.6 执行 `backfill_workspace_file_blobs.py --reverse --apply` 回迁并复核通过，再还原 `.env`、旧发行文件与旧镜像并切回旧栈），存在表结构差异时依次还原 `.env`、旧发行文件与旧镜像后按 §6.2 人工步骤执行 `restore.sh` 恢复；
- **保留现有数据回到旧版前（适用于以上所有保留数据库的回退）**：先停写，在还原 `.env`、旧发行文件和旧镜像之前，用新版 `backend` 执行 `uv run --no-sync python -m src.dalton.storage_refs check --strict --no-fail-fast`（列出全部命中，不在第一处停下）。退出码为 `0` 时直接回退；存在主桶对象引用时，先按 §5.6 执行 `backfill_workspace_file_blobs.py --reverse --apply` 回迁（它只处理 `workspace_files` 的对象指针）再用同一命令复核。复核只剩 `workspace_file_blobs` 登记行时，继续暂停业务写入，保持新版 `backend` 和主桶运行，等正常清理（GC）完成后再复核，退出码为 `0` 才回退。新版从未启动、存储配置从未生效时，按迁移前的分支直接回退；
- **升级后人工回退时补回已解锁的 `.env` 项**：升级成功完成后若需人工回退至旧版本，文件快照还原会保留当前 `.env`。如需恢复升级期间自动释放或经 `--unlock-web-settings` 解除锁定的 `SANDBOX_PROVIDER`、`BRAND_NAME`、`VITE_BRAND_NAME`、`DALTON_TIMEZONE`，先查看升级前自动保存的 `0600` 备份 `<部署目录>/.upgrade-backup/.env.pre-unlock-<时间戳>`（或升级前备份目录），将对应条目补回 `<部署目录>/.env`（或直接整份拷回原 `.env` 并保持 `chmod 600`）；补回 `BRAND_NAME`、`SANDBOX_PROVIDER`、`DALTON_TIMEZONE` 后重建 `backend` 容器即可生效，补回 `VITE_BRAND_NAME` 时需先重新构建 `edge` 镜像再 `up -d`：
  ```bash
  # 查看升级前保留的 4 项原值
  grep -E '^(SANDBOX_PROVIDER|BRAND_NAME|VITE_BRAND_NAME|DALTON_TIMEZONE)=' /opt/dalton/.upgrade-backup/.env.pre-unlock-<时间戳>
  # 补回 BRAND_NAME / SANDBOX_PROVIDER / DALTON_TIMEZONE 后重建 backend 容器
  docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env up -d backend
  # 若同时补回了 VITE_BRAND_NAME，需重建 edge 镜像后再启动
  docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env build edge \
    && docker compose -p "${PROJECT_NAME}" -f docker-compose.yml -f docker-compose.core.yml --env-file .env up -d edge
  ```
- **旧配置名兼容与后续清理**：后端在启动时会自动兼容读取改名前的旧配置名并记录弃用警告（仅记录键名）；若升级或恢复完成后输出提示检测到旧配置名，可按提示运行 `scripts/standalone/env_tokens.sh` 中的 `migrate_renamed_env_keys`（含多行值等复杂语法时按提示手动更新）将 `.env` 清理为新名称。
- **多账号微信迁移（`d049`）升级后外键校验**：`d049` 对热表新增外键采用 `NOT VALID` 以避免停机长锁；升级完成、服务健康后执行 `bash <部署目录>/scripts/standalone/validate_d049_fks.sh` 在独立短事务中逐条执行 `VALIDATE CONSTRAINT` 并确认 `pg_constraint.convalidated = true`。

---

## 7. 常见问题

### 7.1 MinIO 镜像拉取失败（`cgr.dev` 500 或不可达）

核心版默认从 Chainguard 拉取按摘要固定的 MinIO 镜像（`cgr.dev/chainguard/minio@sha256:...`），因为上游官方 `minio/minio` 社区镜像已停止分发并下线。若遇到 `cgr.dev` 临时返回 500 或网络受限，可在 `.env` 中通过 `DALTON_MINIO_IMAGE` 切换备用镜像源（如 AWS ECR Public 上的 Chainguard 镜像或企业内部制品库镜像）：

```dotenv
# 备用源 1：AWS ECR Public 上的 Chainguard MinIO 镜像（按摘要固定版本）
DALTON_MINIO_IMAGE=public.ecr.aws/chainguard/minio@sha256:e70b2b1e74d79457f808710483bd726ff364529ca30736eaa15a6ab547d3a5a7

# 备用源 2：企业内部镜像仓库同步后的镜像（按摘要固定版本）
# DALTON_MINIO_IMAGE=registry.corp.internal/mirror/chainguard/minio@sha256:e70b2b1e74d79457f808710483bd726ff364529ca30736eaa15a6ab547d3a5a7
```

修改 `.env` 后重新拉起 `minio` 服务：

```bash
docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml --env-file .env up -d minio
```

### 7.2 拉取 Docker Hub 镜像被限流（429）

在共享出口 IP 的云主机上构建沙箱镜像或服务镜像时，若遇到 Docker Hub 匿名拉取返回 `429 Too Many Requests`，可通过以下任一方式获得稳定拉取配额：

- **方式 A：登录 Docker Hub 账号**
  ```bash
  docker login
  ```
- **方式 B：在 `/etc/docker/daemon.json` 中添加或补充 `registry-mirrors` 字段**
  1. 若 `/etc/docker/daemon.json` 已存在，先备份原文件：
     ```bash
     [ -f /etc/docker/daemon.json ] && sudo cp /etc/docker/daemon.json /etc/docker/daemon.json.bak
     ```
  2. 用编辑器打开 `/etc/docker/daemon.json`（文件不存在时直接新建），保留已有配置项并加入或补充 `"registry-mirrors"` 字段：
     ```bash
     sudo nano /etc/docker/daemon.json
     ```
     合并后的完整示例（保留已有字段并将镜像源追加到 `"registry-mirrors"`；新建文件时只保留 `"registry-mirrors"` 一项即可）：
     ```json
     {
       "log-driver": "json-file",
       "registry-mirrors": [
         "https://mirror.gcr.io"
       ]
     }
     ```
     如企业内部部署了自建镜像代理（例如 Harbor / Nexus），将上述地址替换为内网镜像源即可。
  3. 保存后先用 Python 检查 `/etc/docker/daemon.json` 的 JSON 语法与顶层对象结构：
     ```bash
     sudo python3 -c 'import json, sys; sys.exit(None if isinstance(json.load(open(sys.argv[1])), dict) else "JSON 顶层必须是对象")' /etc/docker/daemon.json
     ```
  4. 确认上一步退出码为 `0` 后，再执行下一步重启 Docker 并验证基础镜像拉取：
     ```bash
     sudo systemctl daemon-reload
     sudo systemctl restart docker
     docker pull ubuntu:24.04
     ```

配额恢复后，重新构建代码沙箱镜像（或重跑 `init.sh`）：

```bash
docker build -f Dockerfile.sandbox --build-arg INSTALL_AGENT_BROWSER=0 -t langalpha-sandbox:latest .
```

### 7.3 公网 HTTPS 证书签发失败

1. 核对域名解析是否已生效：`dig +short <您的域名>` 返回本机公网 IP。
2. 核对宿主机防火墙（`ufw` / `firewalld`）与云安全组均已放行入站 TCP 80 和 443 端口。
3. 核对宿主机 80/443 端口未被其他进程占用：`ss -tlnp | grep -E ':80 |:443 '`。
4. 查看边缘网关实时日志定位具体原因：
   ```bash
   docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml -f deploy/standalone/docker-compose.tls.yml --env-file .env logs --tail=100 edge
   ```

### 7.4 首次对话等待时间较长

首次运行代码分析需要本地存在 `langalpha-sandbox:latest` 镜像。检查镜像是否已提前构建：

```bash
docker image inspect langalpha-sandbox:latest >/dev/null && echo "已就绪"
```

若尚未构建，提前执行 `docker build -f Dockerfile.sandbox --build-arg INSTALL_AGENT_BROWSER=0 -t langalpha-sandbox:latest .` 即可消除首次对话的构建等待。

### 7.5 自举口令过期或输错次数超限

在服务器执行 `reissue-bootstrap-token` 重置失败计数并生成新的 24 小时有效口令：

```bash
docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml --env-file .env exec -T backend \
  uv run --no-sync python -m src.dalton.auth.cli reissue-bootstrap-token
```

### 7.6 管理员忘记密码

在服务器执行 `reset-password` 交互式设置新密码（命令同时撤销所有旧会话）：

```bash
docker compose -p <项目名> -f docker-compose.yml -f docker-compose.core.yml --env-file .env exec backend \
  uv run --no-sync python -m src.dalton.auth.cli reset-password --email <管理员邮箱>
```

### 7.7 提示无法访问 `/var/run/docker.sock`

确认当前部署账号已加入 `docker` 组并重新登录终端，或将 Rootless Docker 套接字路径写入 `.env` 中的 `DOCKER_HOST_SOCKET` 后重启 `backend`。

### 7.8 磁盘空间增长较快

定期检查未使用的旧容器镜像与已退出沙箱资源：

```bash
docker system df
docker image prune -f
```

同时通过 `backup.sh --retain <N>` 控制本机保留份数，并将历史备份转存至异地存储。

### 7.9 浏览器开发者工具出现 `/api/v1/claude-code/setup` 返回 404

核心安装默认关闭 Claude Code 运行时，浏览器开发者工具里 `/api/v1/claude-code/setup` 返回 404 属于正常情况，照常使用系统即可。
