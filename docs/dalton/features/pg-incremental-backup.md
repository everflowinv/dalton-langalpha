# PostgreSQL 18 增量物理备份与恢复指南

本文档说明 Dalton 的 PostgreSQL 18 增量物理备份与恢复能力，覆盖 **Everflow 生产环境** 与 **独立核心安装（Standalone Core）** 两种形态。核心实现集中于 `scripts/standalone/pg_incremental_lib.py`，两套形态共用同一套备份、校验、保留清理与恢复演练逻辑。

> **能力定位**：增量物理备份**仅包含 PostgreSQL 数据库**，用于部署前快速还原点与快速数据库恢复；**整机灾难恢复**以现有的「数据库 + 对象存储」一致性备份集为准（Everflow 生产每周日 `13:00` 运行，独立核心安装以 `scripts/standalone/backup.sh` / `restore.sh` 为准）。恢复脚本输出中也会同步提示该定位。

---

## 1. 方案概览

- **备份机制**：基于 PostgreSQL 18 原生增量基础备份（`summarize_wal = on`、`wal_summary_keep_time = '14d'`、`archive_mode = off`）。
- **周期策略**：
  - **每周全量**：每个 ISO 自然周首次运行时自动执行一次全量物理备份（`pg_basebackup -Fp -X stream`）。
  - **每天增量**：本周已有完整且校验通过的备份链时，自动基于当前链最新一份备份的 `backup_manifest` 执行增量备份（`pg_basebackup -Fp -X stream --incremental=...`）；自动模式若发现链中任意节点缺失、摘要变化或因超过保留窗口缺少 WAL 摘要，自动改做全量并在日志中记录原因以重建完整链。
  - **部署前手动增量**：通过 `--incremental --tag deploy` 手动触发一次增量备份，通常数分钟内完成。
- **可恢复性**：每份备份均使用 `-X stream` 自带备份窗口内的 WAL；全量备份可直接启动恢复，增量备份经 `pg_combinebackup` 将所属全量与后续增量整链合成后恢复到该份备份的完成时刻。
- **强制校验、集群核对与原子发布**：
  - 备份前通过 `SELECT EXISTS(...)` 检查 `pg_tablespace` 确认仅使用 `pg_default` 与 `pg_global`（发现外置表空间时拒绝并提示先迁移清理），并在备份前后核对 `pg_control_system()` 的 `system_identifier` 与 `backup_manifest` 一致，确保增量链始终属于同一数据库集群；
  - 备份先写入同卷 `.staging/` 目录，经 `pg_verifybackup` 校验通过后原子移入正式目录，同时记录 `backup_manifest` 的 SHA-256 摘要供后续选父与恢复逐份核验；
  - Docker 工具容器以调用者的宿主 `uid:gid`（`--user`）运行，使生成的备份目录归属当前运维用户，方便后续增量、恢复与清理。
- **保留策略、先清理后查空间与并发锁**：
  - 全量备份保留 **2 份**（约两周，可通过 `--retain-fulls` / `DALTON_PG_BASE_RETAIN_FULLS` 调整），每份增量保留至其所属全量被清理为止；
  - 每次备份在同一独占锁内**先执行过期清理**（仅删除整条明确过期且依赖完整的旧链，按「子节点优先、最后删全量」顺序删除），再按 **本次备份预估大小 × 1.2** 检查剩余空间（全量按上一份全量大小估、增量按上一份增量大小估、无历史时按数据库大小估）；若空间仍不足则报错并列出需要空间、现有空间及可手动删除的旧链；
  - 遇到任意备份的元数据缺失或损坏时，保护其所在链上的父增量与全量（归属无法判定时暂停本次清理）并输出告警；
  - 锁文件采用 `O_NOFOLLOW` 打开并核验为普通文件：备份/清理持独占锁（`LOCK_EX`），恢复先以只读方式获取备份归档共享锁（`LOCK_SH`）再校验目标链与空间，全部通过后才创建隔离恢复目录与恢复锁。

---

## 2. 目录结构与文件布局

默认备份与恢复目录：
- **Everflow 生产**：
  - 备份根目录：`/Volumes/EveSSD/Dalton/backups/pg-base`（由 `DALTON_PG_BASE_BACKUP_DIR` 控制）
  - 隔离恢复根目录：`/Volumes/EveSSD/Dalton/backups/pg-restore`（由 `DALTON_PG_BASE_RESTORE_DIR` 控制）
- **独立核心安装**：
  - 备份根目录：`<work-dir>/backups/pg-base`
  - 隔离恢复根目录：`<work-dir>/backups/pg-restore`

目录内容：
```text
pg-base/
├── full-20261130-043000Z/          # 纯格式（plain）全量 PG 备份目录，含 backup_manifest 与 pg_wal/
├── incr-20261201-043000Z/          # 纯格式增量 PG 备份目录，含 backup_manifest 与 pg_wal/
├── incr-20261201-120000Z-deploy/   # 部署前手动增量备份
├── meta/
│   ├── full-20261130-043000Z.json  # 备份元数据（类型、链归属、system_identifier、大小、校验结果）
│   └── incr-20261201-043000Z.json
├── status.json                     # 最新一次运行与最近全量/增量摘要（供运维状态监控读取）
├── .staging/                       # 同卷临时暂存目录
└── .pg-basebackup.lock             # 文件锁（串行化备份/清理并保护恢复读取）

pg-restore/
└── restore-<target_id>-<ts>-<rand>/  # 每次恢复由程序自动新建的唯一合成子目录
```

> 元数据存放在独立的 `meta/` 目录，使每个 PostgreSQL 备份目录保持纯粹，直接支持原生 `pg_verifybackup` 与 `pg_combinebackup`。

---

## 3. 如何使用

### 3.1 开启 PostgreSQL 18 `summarize_wal`（零停机）

在首次使用增量备份前，对目标 PostgreSQL 18 实例执行一次在线配置重载（每条 `ALTER SYSTEM` 单独一个 `-c`）：

```bash
psql -U postgres -d postgres \
  -c "ALTER SYSTEM SET summarize_wal = on" \
  -c "ALTER SYSTEM SET wal_summary_keep_time = '14d'" \
  -c "SELECT pg_reload_conf()"
```

核对参数生效：
```bash
psql -U postgres -d postgres -c "SHOW summarize_wal; SHOW wal_summary_keep_time;"
```

### 3.2 Everflow 生产用法

```bash
# 自动模式（本周尚无有效全量或链有缺损则做全量，完整则做增量）
bash scripts/dalton/ops/prod/pg_incremental_backup.sh

# 强制全量备份
bash scripts/dalton/ops/prod/pg_incremental_backup.sh --full --tag init

# 部署前手动增量备份
bash scripts/dalton/ops/prod/pg_incremental_backup.sh --incremental --tag deploy
```

生产入口每次运行均强制校验 `/Volumes/EveSSD` 已挂载，且备份根、`.staging` 与恢复根均位于同一外置盘设备。定时调度使用 `scripts/dalton/ops/prod/launchd/com.dalton.pg-basebackup.plist.template`（每天 `12:45` 运行，与周日 `13:00` 的 `com.dalton.pg-backup`、`14:00` 的 `com.dalton.data-backup` 和 `17:30` 的 `com.dalton.db-offsite` 错开）。完整启用步骤见 [PG_INCREMENTAL_BACKUP_RUNBOOK.md](../../../scripts/dalton/ops/prod/PG_INCREMENTAL_BACKUP_RUNBOOK.md)。

### 3.3 独立核心安装（Standalone Core）用法

```bash
# 自动模式（默认写入 <work-dir>/backups/pg-base）
bash scripts/standalone/pg_incremental_backup.sh --work-dir /opt/dalton

# 指定 Compose 项目与备份目录执行强制全量
bash scripts/standalone/pg_incremental_backup.sh \
  --work-dir /opt/dalton \
  --project-name dalton \
  --backup-dir /mnt/backups/pg-base \
  --full --tag init

# 升级前手动增量
bash scripts/standalone/pg_incremental_backup.sh \
  --work-dir /opt/dalton \
  --incremental --tag deploy
```

指定 `--project-name`（或 `.env` 中的 `COMPOSE_PROJECT_NAME`）时，脚本严格定位该项目下运行中的 `postgres` 容器，确保连接目标准确。

### 3.4 工具执行模式说明

- **Everflow 生产**：固定采用 **Docker 容器模式**（依赖 Colima 为 `/Volumes/EveSSD/Dalton/backups` 配置的可写挂载），工具容器通过 `docker run --rm --user <uid>:<gid> --network container:<postgres_container>` 经容器回环 `127.0.0.1:5432` 执行 `pg_basebackup` / `pg_verifybackup` / `pg_combinebackup` 并直接写入外置盘，无需宿主机客户端与额外 `pg_hba.conf` 改动。
- **独立核心安装备份**：支持 `--tool-mode auto|docker|host`（对应 `DALTON_PG_BASE_TOOL_MODE`，默认 `auto`）；`docker` 模式直连容器网络，`host` 模式先核对宿主机 TCP 集群 `system_identifier` 一致后再运行本地 PostgreSQL 18 客户端。
- **恢复**：生产与核心安装均固定采用 **Docker 绑定挂载模式**，直接挂载合成目录启动临时容器；若当前环境暂未配置外置盘挂载，脚本会拒绝执行并提示先完成 Colima 挂载或在可直接挂载该目录的另一台机器上恢复。

---

## 4. 如何恢复与演练

恢复脚本先完成全部只读安全校验，再在配置的隔离恢复根目录（默认 `pg-restore/`）下自动创建唯一子目录，使用 `pg_combinebackup` 合成并通过 `pg_verifybackup` 校验，最后以绑定挂载方式在全新的临时容器中启动 PostgreSQL 18，等待恢复完成后打印各主要 `public` 表行数。

### 4.1 演练与恢复命令

**Everflow 生产（演练后自动清理容器与合成目录）**：
```bash
# 恢复最新一份备份并在核对行数后自动清理本次创建的全部临时资源
bash scripts/dalton/ops/prod/pg_incremental_restore.sh --cleanup

# 恢复到指定历史增量节点，并保留临时容器以便人工核查数据（结束后按脚本打印的 Cleanup 命令清理）
bash scripts/dalton/ops/prod/pg_incremental_restore.sh \
  --target incr-20261201-043000Z
```

**独立核心安装**：
```bash
bash scripts/standalone/pg_incremental_restore.sh \
  --work-dir /opt/dalton \
  --backup-dir /opt/dalton/backups/pg-base \
  --cleanup
```

### 4.2 生产隔离与资源清理保护

- **配置固定恢复根与先校验后写入**：恢复根固定取自配置值（`DALTON_PG_BASE_RESTORE_DIR` 或默认 `pg-restore/`），入口统一拒绝自定义输出目录、自定义卷名与 `~` 路径，先解析一次绝对真实路径并用于全部校验与执行；校验全量通过前保持磁盘零写入。
- **全机运行中数据库与当前 Compose 项目保护**：共享库采用动态发现机制，始终检查本机所有运行中的 PostgreSQL 容器与当前 Compose 项目（独立核心安装通过 `scripts/standalone/_compose_env.sh` 读取 `.env` 中的 `COMPOSE_PROJECT_NAME`）的容器及卷挂载源路径；由本工具自身创建的临时恢复容器按 Docker 标签即时读取恢复根 `.runs/<token>.json` 运行记录并核对完整容器 ID 后自动排除，既支持连续或并发演练，又阻断任何与真实业务数据库挂载重叠的写入。
- **全过程异常清理与统一权限处理**：异常清理覆盖 `pg_combinebackup` 合成与 `pg_verifybackup` 校验全过程，按本次运行记录的容器与合成目录分别删除并核验；临时容器使用 `docker rm -f -v` 连同匿名卷一并移除，手动清理命令复用与自动清理相同的容器内 root 权限处理（删除绑定挂载的数据目录）并对路径做 shell 安全引用。

---

## 5. 运维状态与超期告警（Everflow 生产）

`scripts/dalton/ops/prod/export_ops_status.py` 提供 `ops-pg-basebackup` 运维任务项，每 60 秒以备份任务 `com.dalton.pg-basebackup.plist` 的实际配置优先解析备份目录（`ProgramArguments --backup-dir` → plist `EnvironmentVariables` → 环境变量兜底）：
- **状态展示**：输出最近一次全量与最近一次增量的完成时间、大小、校验状态及下次计划时间；对 `status.json` 摘要槽位校验类型，优先以有效 `meta/*.json` 确定各自最新记录，坏记录仅隔离在本任务状态中。
- **超期告警阈值**：
  - **全量超期（8 天）**：距最近校验通过的全量备份超过 8 天（192 小时）时触发 `full_overdue`；
  - **增量超期（36 小时）**：严格按最近校验通过的**增量备份**计时，超过 36 小时触发 `incremental_overdue`。
  - **每周全量当天豁免与运行中锁保护**：当当前 ISO 自然周内**恰好存在 1 份**校验通过的全量备份、该全量完成时间在 **26 小时**以内（覆盖次日计划增量的完成窗口）、且上一份增量距今在 62 小时以内（或首周尚无历史增量）时，豁免增量超期告警；同时当 `.pg-basebackup.lock` 正被运行中的备份任务持有时抑制增量超期告警，避免定时任务执行期间误报。
- **告警通道与去重**：复用本机渠道网关 `POST /internal/ops-alerts`（`code: "backup_failed"`）投递，内置 6 小时冷却状态文件（`var/dalton/ops/pg_basebackup_alert_state.json`），恢复正常后自动重置。

---

## 6. 环境变量清单

| 变量名 | 默认值 | 适用范围 | 说明 |
|---|---|---|---|
| `DALTON_PG_BASE_BACKUP_DIR` | Core: `<work-dir>/backups/pg-base`；Everflow: `/Volumes/EveSSD/Dalton/backups/pg-base` | 通用 | 增量物理备份根目录（备份脚本与运维状态导出共用） |
| `DALTON_PG_BASE_RESTORE_DIR` | Core: `<work-dir>/backups/pg-restore`；Everflow: `/Volumes/EveSSD/Dalton/backups/pg-restore` | 通用 | 隔离恢复根目录 |
| `DALTON_PG_BASE_RETAIN_FULLS` | `2` | 通用 | 保留的已校验全量备份份数（约两周；每份增量保留到所属全量被清理为止） |
| `DALTON_PG_BASE_RETAIN_WEEKS` | 兼容回退 | 通用 | 旧版兼容变量（当 `DALTON_PG_BASE_RETAIN_FULLS` 未设置时作为保留份数回退） |
| `DALTON_PG_BASE_MIN_FREE_GB` | `0`（按预估大小 × 1.2） | 通用 | 可选额外最低可用空间下限（GB），与「本次预估大小 × 1.2」取较大值 |
| `DALTON_PG_BASE_TOOL_MODE` | `auto` | 通用 | 工具执行模式（`auto` / `docker` / `host`） |
| `DALTON_PG_BIN_DIR` | 空（自动检索） | 通用 | 宿主机 PostgreSQL 18 客户端工具目录 |
| `DALTON_PG_BASEBACKUP_DETAIL_LOG` | `~/Library/Logs/dalton-pg-basebackup-detail.log` | Everflow 生产 | Everflow 宿主机详细错误日志文件 |
| `DALTON_PG_BASEBACKUP_PLIST_FILE` | `~/Library/LaunchAgents/com.dalton.pg-basebackup.plist` | Everflow 生产 | `export_ops_status.py` 读取的 launchd plist 路径 |
| `DALTON_PG_BASEBACKUP_ALERT_STATE_FILE` | `var/dalton/ops/pg_basebackup_alert_state.json` | Everflow 生产 | `export_ops_status.py` 告警冷却状态文件路径 |

---

## 7. 与逻辑备份的分工

`deploy_main.sh` 的部署前还原点固定使用增量物理备份（`pg_incremental_backup.sh --incremental --tag deploy`）。逻辑备份 `pg_dump`（`com.dalton.pg-backup`）每周日运行一次，作为跨大版本的逻辑备份兜底和一致性备份集的数据库部分。
