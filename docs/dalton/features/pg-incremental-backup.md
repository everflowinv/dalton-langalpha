# PostgreSQL 18 增量物理备份与恢复指南

本文档说明 Dalton 的 PostgreSQL 18 增量物理备份与恢复能力，覆盖 **Everflow 生产环境** 与 **独立核心安装（Standalone Core）** 两种形态。核心实现集中于 `scripts/standalone/pg_incremental_lib.py`，两套形态共用同一套备份、校验、保留清理与恢复演练逻辑。

---

## 1. 方案概览

- **备份机制**：基于 PostgreSQL 18 原生增量基础备份（`summarize_wal = on`、`wal_summary_keep_time = '14d'`、`archive_mode = off`）。
- **周期策略**：
  - **每周全量**：每个 ISO 自然周首次运行时自动执行一次全量物理备份（`pg_basebackup -Fp -X stream`）。
  - **每天增量**：本周已有校验通过的全量备份时，自动基于当前链最新一份备份的 `backup_manifest` 执行增量备份（`pg_basebackup -Fp -X stream --incremental=...`）。
  - **部署前手动增量**：通过 `--incremental --tag deploy` 手动触发一次增量备份，通常数分钟内完成。
- **独立可恢复性**：每份全量与增量备份均使用 `-X stream` 自带备份窗口内的 WAL，可恢复到任一份已校验备份的完成时刻。
- **强制校验与原子发布**：每份备份先写入同卷 `.staging/` 目录，经 `pg_verifybackup` 校验通过后才原子移入正式目录并写入元数据。
- **保留策略**：全量备份保留 **4 周**（可通过 `--retain-weeks` 调整），同时始终保留最新一份有效全量；每份增量随所属全量一起保留，在所属全量过期时按「先删增量、再删全量」的顺序整链清理。

---

## 2. 目录结构与文件布局

默认备份根目录：
- **Everflow 生产**：`/Volumes/EveSSD/Dalton/backups/pg-base`（可通过 `DALTON_PG_BASE_BACKUP_DIR` 覆盖）
- **独立核心安装**：`<work-dir>/backups/pg-base`（可通过 `--backup-dir` 或 `DALTON_PG_BASE_BACKUP_DIR` 覆盖）

目录内容：
```text
pg-base/
├── full-20261130-043000Z/          # 完整纯格式（plain）PG 备份目录，含 backup_manifest 与 pg_wal/
├── incr-20261201-043000Z/          # 增量纯格式 PG 备份目录，含 backup_manifest 与 pg_wal/
├── incr-20261201-120000Z-deploy/   # 部署前手动增量备份
├── meta/
│   ├── full-20261130-043000Z.json  # 备份元数据（类型、链归属、大小、校验结果）
│   └── incr-20261201-043000Z.json
├── status.json                     # 最新一次运行与最近全量/增量摘要（供运维状态监控读取）
├── .staging/                       # 同卷临时暂存目录
└── .pg-basebackup.lock             # 互斥文件锁（串行化并发备份与清理）
```

> 元数据存放在独立的 `meta/` 目录，使每个 PostgreSQL 备份目录保持纯粹，直接支持原生 `pg_verifybackup` 与 `pg_combinebackup`。

---

## 3. 如何使用

### 3.1 开启 PostgreSQL 18 `summarize_wal`（零停机）

在首次使用增量备份前，对目标 PostgreSQL 18 实例执行一次在线配置重载：

```sql
ALTER SYSTEM SET summarize_wal = on;
ALTER SYSTEM SET wal_summary_keep_time = '14d';
SELECT pg_reload_conf();
```

确认摘要生效：
```sql
SHOW summarize_wal;
SHOW wal_summary_keep_time;
SELECT count(*) FROM pg_available_wal_summaries();
```

### 3.2 Everflow 生产用法

```bash
# 自动模式（本周尚无有效全量则做全量，已有则做增量）
bash scripts/dalton/ops/prod/pg_incremental_backup.sh

# 强制全量备份
bash scripts/dalton/ops/prod/pg_incremental_backup.sh --full --tag init

# 部署前手动增量备份
bash scripts/dalton/ops/prod/pg_incremental_backup.sh --incremental --tag deploy
```

定时调度使用 `scripts/dalton/ops/prod/launchd/com.dalton.pg-basebackup.plist.template`（默认每天 `04:30` 运行，与 `03:00` 的 `com.dalton.pg-backup` 和 `03:40` 的 `com.dalton.db-offsite` 错开）。完整启用步骤见 [PG_INCREMENTAL_BACKUP_RUNBOOK.md](../../../scripts/dalton/ops/prod/PG_INCREMENTAL_BACKUP_RUNBOOK.md)。

### 3.3 独立核心安装（Standalone Core）用法

```bash
# 自动模式（默认写入 <work-dir>/backups/pg-base）
bash scripts/standalone/pg_incremental_backup.sh --work-dir /opt/dalton

# 指定备份目录并执行强制全量
bash scripts/standalone/pg_incremental_backup.sh \
  --work-dir /opt/dalton \
  --backup-dir /mnt/backups/pg-base \
  --full --tag init

# 升级前手动增量
bash scripts/standalone/pg_incremental_backup.sh \
  --work-dir /opt/dalton \
  --incremental --tag deploy
```

Linux 服务器可通过 `cron` 或 `systemd timer` 每日定时调用上述脚本（无需修改 `docker-compose.yml` 或 `docker-compose.core.yml`，默认通过同镜像临时容器共享 PostgreSQL 网络命名空间执行 `pg_basebackup`）。

### 3.4 工具执行模式说明

脚本支持 `--tool-mode auto|docker|host`（对应 `DALTON_PG_BASE_TOOL_MODE`，默认 `auto`）：
- **`docker` 模式**：使用与 PostgreSQL 容器相同的镜像通过 `docker run --rm --network container:<postgres_container>` 执行 `pg_basebackup` / `pg_verifybackup` / `pg_combinebackup`，直接经容器内回环地址 `127.0.0.1:5432` 连接，无需宿主机安装 PostgreSQL 18 客户端。
- **`host` 模式**：使用宿主机本地 PostgreSQL 18+ 客户端工具（自动检索 `DALTON_PG_BIN_DIR`、`/opt/homebrew/opt/postgresql@18/bin`、`/usr/lib/postgresql/18/bin` 与 `PATH`），经 `127.0.0.1:${PG_HOST_PORT:-5432}` 连接并直接写入外置盘，适合 macOS Colima 仅挂载用户目录的场景。
- **`auto` 模式**：先探测 Docker 能否直接挂载备份目录，可用时走 `docker` 模式，否则自动切换 `host` 模式；若两者均不可用则立即报错并给出操作提示。

---

## 4. 如何恢复与演练

恢复脚本会将指定备份（默认最新一份校验通过的备份）对应的整条链（`全量 -> 增量 1 -> ... -> 目标备份`）通过 `pg_combinebackup` 合成到一个全新的空目录，先运行 `pg_verifybackup` 验证合成结果，再在**全新的临时容器**中启动 PostgreSQL 18，等待 WAL 恢复完成后打印各主要 `public` 表行数。

### 4.1 演练与恢复命令

**Everflow 生产（演练后自动清理临时容器）**：
```bash
# 恢复最新一份备份并在核对行数后自动清理临时容器
bash scripts/dalton/ops/prod/pg_incremental_restore.sh --cleanup

# 恢复到指定历史增量节点，并保留临时容器以便人工核查数据
bash scripts/dalton/ops/prod/pg_incremental_restore.sh \
  --target incr-20261201-043000Z \
  --output-dir /Volumes/EveSSD/Dalton/backups/pg-base-drill-01
```

**独立核心安装**：
```bash
bash scripts/standalone/pg_incremental_restore.sh \
  --work-dir /opt/dalton \
  --backup-dir /opt/dalton/backups/pg-base \
  --cleanup
```

### 4.2 生产数据卷保护机制

恢复脚本在合成和启动前执行严格的目标校验：
- 仅接受全新且为空的输出目录，同时要求输出目录位于备份归档目录之外；
- 仅接受全新且唯一命名的临时容器与临时卷；
- 检测到目标命中生产容器名（如 `dalton-langalpha-postgres-1`、`postgres`）、生产数据卷名（如 `langalpha-postgresql-data` 或当前源数据库容器挂载的卷）或系统受保护目录时，立即报错退出并保持原环境不变。

---

## 5. 运维状态与超期告警（Everflow 生产）

`scripts/dalton/ops/prod/export_ops_status.py` 新增 `ops-pg-basebackup` 运维任务项，每 60 秒读取 `pg-base/status.json`（及 `meta/*.json`）与 `com.dalton.pg-basebackup` 状态：
- **状态展示**：记录最近一次全量与最近一次增量的完成时间、大小、是否通过 `pg_verifybackup` 校验，以及下一次定时运行时间。
- **超期告警阈值**：
  - 超过 **36 小时**没有校验通过的新备份（含全量或增量；全量备份日会重置 36 小时计时窗口，避免误报）；
  - 超过 **8 天**没有校验通过的全量备份。
- **告警通道与去重**：复用现有本机渠道网关 `POST /internal/ops-alerts`（`code: "backup_failed"`）投递，内置 6 小时冷却状态文件（`var/dalton/ops/pg_basebackup_alert_state.json`），恢复正常后自动重置。

---

## 6. 环境变量清单

| 变量名 | 默认值 | 适用范围 | 说明 |
|---|---|---|---|
| `DALTON_PG_BASE_BACKUP_DIR` | Core: `<work-dir>/backups/pg-base`；Everflow: `/Volumes/EveSSD/Dalton/backups/pg-base` | 通用 | 增量物理备份根目录 |
| `DALTON_PG_BASE_RETAIN_WEEKS` | `4` | 通用 | 全量备份链保留周数 |
| `DALTON_PG_BASE_MIN_FREE_GB` | Core: `1`；Everflow: `50` | 通用 | 备份前目标盘最低可用空间下限（GB），并与库体积动态乘数取较大值 |
| `DALTON_PG_BASE_TOOL_MODE` | `auto` | 通用 | 工具执行模式（`auto` / `docker` / `host`） |
| `DALTON_PG_BIN_DIR` | 空（自动检索） | 通用 | 宿主机 PostgreSQL 18 客户端工具目录 |
| `DALTON_PG_BASE_RESTORE_DIR` | 自动生成临时目录 | 通用 | 恢复脚本 `pg_combinebackup` 默认输出目录 |
| `DALTON_PG_BASEBACKUP_DETAIL_LOG` | `~/Library/Logs/dalton-pg-basebackup-detail.log` | Everflow 生产 | Everflow 宿主机详细错误日志文件 |

---

## 7. 旧版每日 `pg_dump` 退役节奏

当前阶段保留每日 `pg_dump`（`com.dalton.pg-backup`）与新增量物理备份并行运行；在生产完成真实恢复演练且增量物理备份连续 **2 周**运行正常后，可将每日 `pg_dump` 调整为每周一次（作为跨大版本逻辑备份兜底），并将 `deploy_main.sh` 的部署前备份切换至增量物理备份。
