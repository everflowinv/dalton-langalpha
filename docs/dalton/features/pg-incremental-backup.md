# PostgreSQL 18 增量物理备份与恢复指南

本文档说明 Dalton 的 PostgreSQL 18 增量物理备份与恢复能力，覆盖 **Everflow 生产环境** 与 **独立核心安装（Standalone Core）** 两种形态。核心实现集中于 `scripts/standalone/pg_incremental_lib.py`，两套形态共用同一套备份、校验、保留清理与恢复演练逻辑。

---

## 1. 方案概览

- **备份机制**：基于 PostgreSQL 18 原生增量基础备份（`summarize_wal = on`、`wal_summary_keep_time = '14d'`、`archive_mode = off`）。
- **周期策略**：
  - **每周全量**：每个 ISO 自然周首次运行时自动执行一次全量物理备份（`pg_basebackup -Fp -X stream`）。
  - **每天增量**：本周已有完整且校验通过的备份链时，自动基于当前链最新一份备份的 `backup_manifest` 执行增量备份（`pg_basebackup -Fp -X stream --incremental=...`）；自动模式若发现链中任意节点缺失或损坏，自动改做全量以重建完整链。
  - **部署前手动增量**：通过 `--incremental --tag deploy` 手动触发一次增量备份，通常数分钟内完成。
- **可恢复性**：每份备份均使用 `-X stream` 自带备份窗口内的 WAL；全量备份可直接启动恢复，增量备份经 `pg_combinebackup` 将所属全量与后续增量整链合成后恢复到该份备份的完成时刻。
- **强制校验、集群核对与原子发布**：
  - 备份前检查 `pg_tablespace` 确认仅使用 `pg_default` 与 `pg_global`（发现外置表空间时拒绝并提示先迁移清理），并在备份前后核对 `pg_control_system()` 的 `system_identifier` 与 `backup_manifest` 一致，确保增量链始终属于同一数据库集群；
  - 备份先写入同卷 `.staging/` 目录，经 `pg_verifybackup` 校验通过后原子移入正式目录，同时记录 `backup_manifest` 的 SHA-256 摘要供后续选父与恢复逐份核验；
  - Docker 工具容器以调用者的宿主 `uid:gid`（`--user`）运行，使生成的备份目录归属当前运维用户，方便后续增量、恢复与清理。
- **保留策略与并发锁**：
  - 全量备份保留 **4 周**（可通过 `--retain-weeks` 调整），始终保留最新一份有效全量；
  - 每份增量随所属全量一起保留，在所属全量过期时按「子节点优先（最深层增量先删）、最后删全量」的顺序整链清理；
  - 备份/清理持独占锁（`LOCK_EX`），恢复在完成全部只读安全校验后于隔离恢复根内建锁，并对备份根现有锁文件以只读共享锁（`LOCK_SH`）保护，确保并发恢复读取期间历史链完整稳定。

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

生产入口每次运行均强制校验 `/Volumes/EveSSD` 已挂载，且备份根、`.staging` 与恢复根均位于同一外置盘设备。定时调度使用 `scripts/dalton/ops/prod/launchd/com.dalton.pg-basebackup.plist.template`（每天 `04:30` 运行，与 `03:00` 的 `com.dalton.pg-backup` 和 `03:40` 的 `com.dalton.db-offsite` 错开）。完整启用步骤见 [PG_INCREMENTAL_BACKUP_RUNBOOK.md](../../../scripts/dalton/ops/prod/PG_INCREMENTAL_BACKUP_RUNBOOK.md)。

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

脚本支持 `--tool-mode auto|docker|host`（对应 `DALTON_PG_BASE_TOOL_MODE`，默认 `auto`）：
- **`docker` 模式**：使用与 PostgreSQL 容器相同的镜像通过 `docker run --rm --user <uid>:<gid> --network container:<postgres_container>` 执行 `pg_basebackup` / `pg_verifybackup` / `pg_combinebackup`，直接经容器内回环地址 `127.0.0.1:5432` 连接。
- **`host` 模式**：使用宿主机本地 PostgreSQL 18+ 客户端工具（自动检索 `DALTON_PG_BIN_DIR`、`/opt/homebrew/opt/postgresql@18/bin`、`/usr/lib/postgresql/18/bin` 与 `PATH`），先通过宿主机 TCP 核对 `system_identifier` 与目标容器一致后再执行备份并直接写入外置盘。
- **`auto` 模式**：先探测 Docker 能否直接挂载备份目录，可用时走 `docker` 模式，否则自动切换 `host` 模式。

---

## 4. 如何恢复与演练

恢复脚本先从全量根逐份校验整条依赖链（每份 `backup_manifest` 存在、已通过 `pg_verifybackup`、父子连续、`system_identifier` 一致），再在隔离恢复根目录（默认 `pg-restore/`）下自动创建唯一子目录，核验目标盘可用空间 ≥ 备份链总大小 × 1.2，使用 `pg_combinebackup` 合成并通过 `pg_verifybackup` 校验，最后在全新的临时容器中启动 PostgreSQL 18，等待恢复完成后打印各主要 `public` 表行数。

### 4.1 演练与恢复命令

**Everflow 生产（演练后自动清理容器、临时卷与合成目录）**：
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
  --restore-root /opt/dalton/backups/pg-restore \
  --cleanup
```

### 4.2 生产隔离与资源清理保护

- **先校验、后写入的隔离恢复根**：恢复先完成全部只读安全校验（确认备份根与恢复根处于同一文件系统设备号、确认生产容器/卷挂载边界、逐份核验整条备份链的 `verified` 布尔标记与 `manifest_sha256` 摘要、校验空间 ≥ 链总大小 × 1.2），全部通过后才创建隔离恢复根、写入恢复根锁文件并开始合成。
- **生产挂载与卷严格保护**：独立核心安装恢复入口自动按 Compose 项目定位运行中的 `postgres` 容器，生产入口默认绑定 `dalton-langalpha-postgres-1`；遇到容器或卷挂载信息查询失败、空挂载列表或找不到运行中数据库时立即拒绝，同时拒绝任何与生产容器名、生产卷名、生产挂载路径及其子路径重叠的目标。
- **全过程异常清理与本次资源独占**：异常清理覆盖 `pg_combinebackup` 合成与 `pg_verifybackup` 校验全过程，按容器、卷、合成目录分别处理失败；临时容器使用 `docker rm -f -v` 连同匿名卷一并移除，临时命名卷按本次唯一随机标签校验归属后才写入或删除，手动清理命令自动对路径做 shell 安全引用。

---

## 5. 运维状态与超期告警（Everflow 生产）

`scripts/dalton/ops/prod/export_ops_status.py` 提供 `ops-pg-basebackup` 运维任务项，每 60 秒读取备份目录（按 `DALTON_PG_BASE_BACKUP_DIR` → `com.dalton.pg-basebackup.plist` 配置 → `${DALTON_BACKUP_ROOT}/pg-base` 与备份脚本共用同一路径配置）：
- **状态展示**：输出最近一次全量与最近一次增量的完成时间、大小、校验状态及下次计划时间；对每条元数据逐字段校验，坏记录仅反映在本任务状态中，其余运维状态正常导出。
- **超期告警阈值**：
  - **全量超期（8 天）**：距最近校验通过的全量备份超过 8 天（192 小时）时触发 `full_overdue`；
  - **增量超期（36 小时）**：严格按最近校验通过的**增量备份**计时，超过 36 小时触发 `incremental_overdue`。
  - **每周全量当天豁免规则**：仅当当前 ISO 自然周内**恰好存在 1 份**校验通过的全量备份、该全量完成时间在 24 小时以内、且上一份增量距今在 60 小时以内（或首周尚未产生增量）时，给予 24 小时豁免窗口，避免每周全量当天误报；同一周内连续做多份全量时仍按 36 小时对增量计时。
- **告警通道与去重**：复用本机渠道网关 `POST /internal/ops-alerts`（`code: "backup_failed"`）投递，内置 6 小时冷却状态文件（`var/dalton/ops/pg_basebackup_alert_state.json`），恢复正常后自动重置。

---

## 6. 环境变量清单

| 变量名 | 默认值 | 适用范围 | 说明 |
|---|---|---|---|
| `DALTON_PG_BASE_BACKUP_DIR` | Core: `<work-dir>/backups/pg-base`；Everflow: `/Volumes/EveSSD/Dalton/backups/pg-base` | 通用 | 增量物理备份根目录（备份脚本与运维状态导出共用） |
| `DALTON_PG_BASE_RESTORE_DIR` | Core: `<work-dir>/backups/pg-restore`；Everflow: `/Volumes/EveSSD/Dalton/backups/pg-restore` | 通用 | 隔离恢复根目录 |
| `DALTON_PG_BASE_RETAIN_WEEKS` | `4` | 通用 | 全量备份链保留周数 |
| `DALTON_PG_BASE_MIN_FREE_GB` | Core: `1`；Everflow: `50` | 通用 | 备份前目标盘最低可用空间下限（GB），并与库体积动态乘数取较大值 |
| `DALTON_PG_BASE_TOOL_MODE` | `auto` | 通用 | 工具执行模式（`auto` / `docker` / `host`） |
| `DALTON_PG_BIN_DIR` | 空（自动检索） | 通用 | 宿主机 PostgreSQL 18 客户端工具目录 |
| `DALTON_PG_BASEBACKUP_DETAIL_LOG` | `~/Library/Logs/dalton-pg-basebackup-detail.log` | Everflow 生产 | Everflow 宿主机详细错误日志文件 |
| `DALTON_PG_BASEBACKUP_PLIST_FILE` | `~/Library/LaunchAgents/com.dalton.pg-basebackup.plist` | Everflow 生产 | `export_ops_status.py` 读取的 launchd plist 路径 |
| `DALTON_PG_BASEBACKUP_ALERT_STATE_FILE` | `var/dalton/ops/pg_basebackup_alert_state.json` | Everflow 生产 | `export_ops_status.py` 告警冷却状态文件路径 |

---

## 7. 旧版每日 `pg_dump` 退役节奏

当前阶段保留每日 `pg_dump`（`com.dalton.pg-backup`）与新增量物理备份并行运行；在生产完成真实恢复演练且增量物理备份连续 **2 周**运行正常后，可将每日 `pg_dump` 调整为每周一次（作为跨大版本逻辑备份兜底），并将 `deploy_main.sh` 的部署前备份切换至增量物理备份。
