# Everflow 生产 PostgreSQL 18 增量物理备份启用手册

本手册用于在 Everflow 生产 Mac（PostgreSQL 18.6 容器 `dalton-langalpha-postgres-1`，镜像 `dalton-postgres:18-pgvector`，数据卷 `langalpha-postgresql-data`）上**在线启用**每周全量 + 每天增量的物理备份，全程零停机、保持数据库在线提供服务。

架构特点：
- 使用 PostgreSQL 18 原生增量基础备份：`summarize_wal = on`、`wal_summary_keep_time = '14d'`、`archive_mode = off`（每份备份用 `pg_basebackup -Fp -X stream` 自带备份期间 WAL；全量备份可直接恢复，增量备份经 `pg_combinebackup` 与所属全量链合成后恢复到该份备份完成时刻）。
- 备份目录位于外置固态盘 `/Volumes/EveSSD/Dalton/backups/pg-base`，隔离恢复目录位于 `/Volumes/EveSSD/Dalton/backups/pg-restore`；生产入口每次运行均强制核验外置盘已挂载且备份根、`.staging` 与恢复根处于同一外置盘设备。
- 每份备份在通过 `pg_verifybackup` 校验与集群 `system_identifier` 一致性核对后才发布生效。
- 全量保留 4 周；每份增量随所属全量一起保留，并在对应全量过期时按子节点优先顺序整链清理。
- 现有每日 `pg_dump`（`com.dalton.pg-backup`，每天 `03:00`）与 `deploy_main.sh` 保持原样并行运行，待恢复演练通过且连续 2 周增量备份稳定后，在后续轮次将每日 `pg_dump` 调整为每周一次并接入 `deploy_main.sh`。

---

## 0. 启用前检查

1. **确认外置盘已挂载且剩余空间充足（建议 ≥ 150 GB）**：
   ```bash
   df -h /Volumes/EveSSD
   mkdir -p /Volumes/EveSSD/Dalton/backups/pg-base /Volumes/EveSSD/Dalton/backups/pg-restore
   ```
   **预期输出**：`/Volumes/EveSSD` 挂载正常，可用空间大于当前数据库体积（约 32 GB）的 1.25 倍以上。

2. **确认 PostgreSQL 18 容器运行正常及当前参数**：
   ```bash
   docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -c \
     "SELECT version(); SHOW wal_level; SHOW archive_mode; SHOW summarize_wal; SHOW wal_summary_keep_time;"
   ```
   **预期输出**：
   - `version` 显示 `PostgreSQL 18.x`
   - `wal_level` 为 `replica`（或 `logical`）
   - `archive_mode` 为 `off`
   - `summarize_wal` 当前为 `off`

3. **确认备份工具执行通道（自动模式支持 Docker 直挂与宿主机 PostgreSQL 18 客户端两种方式）**：
   - 脚本默认以 `--tool-mode auto` 运行：先探测 Docker 能否直接挂载外置盘备份目录；当 Colima 仅挂载 `$HOME`、外置盘 `/Volumes/EveSSD` 由宿主机直接访问时，脚本自动切换到宿主机 PostgreSQL 18 客户端（`pg_basebackup` / `pg_verifybackup` / `pg_combinebackup`），经 `127.0.0.1:5432` 直连数据库并直接写入外置盘。
   - 若宿主机需使用客户端工具，可通过 Homebrew 安装：
     ```bash
     brew install postgresql@18
     /opt/homebrew/opt/postgresql@18/bin/pg_basebackup --version
     ```
     **预期输出**：`pg_basebackup (PostgreSQL) 18.x`。

4. **（仅宿主机模式需要时）按单个 Docker 网桥网关 `/32` 放行 `postgres` 复制连接**：
   > **生产配置改动边界说明**：除第 1 步开启 `summarize_wal` / `wal_summary_keep_time` 外，本步是整个启用流程中**唯一**超出只读备份范围的生产配置改动，仅在宿主机模式连接 `127.0.0.1:5432` 遇到 `no pg_hba.conf entry for replication connection` 时执行，且通过 `pg_reload_conf()` 在线生效、零停机。

   先查看现有复制规则与容器所在 Docker 网桥网关的单个 IP 地址：
   ```bash
   docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -c \
     "SELECT line_number, type, database, user_name, address, auth_method FROM pg_hba_file_rules WHERE 'replication' = ANY(database);"
   BRIDGE_GW="$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.Gateway}}{{"\n"}}{{end}}' dalton-langalpha-postgres-1 | sed '/^$/d' | head -n 1)"
   echo "Docker bridge gateway: ${BRIDGE_GW}"
   ```
   **预期输出**：打印出单个 IPv4 网关地址（例如 `172.18.0.1`）。

   确认该单地址为合法 IPv4 且仅授权给 `postgres` 用户的 `replication` 连接，追加带标记的 `/32` 规则并在线重载：
   ```bash
   [[ "${BRIDGE_GW}" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || { echo "无效 IPv4 网关地址：${BRIDGE_GW}"; exit 1; }
   docker exec dalton-langalpha-postgres-1 sh -c \
     "printf 'host replication postgres %s/32 scram-sha-256 # dalton-pg-basebackup-host\n' '${BRIDGE_GW}' >> \"\$PGDATA/pg_hba.conf\""
   docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -c "SELECT pg_reload_conf();"
   ```

   **核对已生效**：
   ```bash
   docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -c \
     "SELECT line_number, type, database, user_name, address, netmask, auth_method FROM pg_hba_file_rules WHERE 'replication' = ANY(database);"
   ```
   **预期输出**：列表新增一行：`database={replication}`、`user_name={postgres}`、`address=${BRIDGE_GW}`、`netmask=255.255.255.255`、`auth_method=scram-sha-256`。

   **失败回退**：
   ```bash
   docker exec dalton-langalpha-postgres-1 sh -c \
     "grep -v '# dalton-pg-basebackup-host$' \"\$PGDATA/pg_hba.conf\" > \"\$PGDATA/pg_hba.conf.tmp\" && mv \"\$PGDATA/pg_hba.conf.tmp\" \"\$PGDATA/pg_hba.conf\""
   docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -c "SELECT pg_reload_conf();"
   ```
   再次执行上方核对查询，确认该 `/32` 规则已移除。

---

## 1. 在线开启 `summarize_wal` 并设置保留窗口（零停机）

执行以下命令（每条 `ALTER SYSTEM` 单独一个 `-c`；`pg_reload_conf()` 仅重载配置，现有连接照常工作）：

```bash
docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres \
  -c "ALTER SYSTEM SET summarize_wal = on" \
  -c "ALTER SYSTEM SET wal_summary_keep_time = '14d'" \
  -c "SELECT pg_reload_conf()"
```

**预期输出**：
```text
ALTER SYSTEM
ALTER SYSTEM
 pg_reload_conf
----------------
 t
(1 row)
```

核对参数已生效：
```bash
docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -c \
  "SHOW summarize_wal; SHOW wal_summary_keep_time; SHOW archive_mode;"
```
**预期输出**：
- `summarize_wal`: `on`
- `wal_summary_keep_time`: `14d`
- `archive_mode`: `off`

查看 WAL 摘要视图就绪情况（`walsummarizer` 后台进程会在下次检查点或 WAL 切换后产出记录；如当前刚开启为空，执行第 2 步 `pg_basebackup` 时会自动触发检查点并生成首条摘要）：
```bash
docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -c \
  "SELECT count(*) AS summary_count, min(start_lsn), max(end_lsn) FROM pg_available_wal_summaries();"
```

**失败回退**：
```bash
docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres \
  -c "ALTER SYSTEM RESET summarize_wal" \
  -c "ALTER SYSTEM RESET wal_summary_keep_time" \
  -c "SELECT pg_reload_conf()"
```
执行后立即恢复默认关闭状态，对运行中业务零影响。

---

## 2. 执行首份全量物理备份并核验 WAL 摘要

`pg_basebackup` 执行开始时会自动触发检查点，促使 `walsummarizer` 后台进程生成 WAL 摘要文件，因此可直接执行首份全量备份：

```bash
cd ~/Projects/dalton-langalpha
bash scripts/dalton/ops/prod/pg_incremental_backup.sh --full --tag init
```

**预期输出**（终端末行输出与 `backup.sh` 风格一致的一行总结）：
```text
2026-11-30 10:05:12 ok  32.1G /Volumes/EveSSD/Dalton/backups/pg-base/full-20261130-150000Z-init id=full-20261130-150000Z-init kind=full tag=init verified=true
```

核对 WAL 摘要、元数据与状态文件已落盘：
```bash
docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -c \
  "SELECT count(*) AS summary_count, min(start_lsn), max(end_lsn) FROM pg_available_wal_summaries();"
cat /Volumes/EveSSD/Dalton/backups/pg-base/status.json
ls -la /Volumes/EveSSD/Dalton/backups/pg-base/meta/
```
**预期输出**：
- `summary_count >= 1`，`min(start_lsn)` 与 `max(end_lsn)` 均返回有效 LSN。
- `status.json` 中 `last_run_ok` 为 `true`，`latest_full.verified` 为 `true`，且包含 `system_identifier`。

**失败回退**：备份过程先写入 `/Volumes/EveSSD/Dalton/backups/pg-base/.staging/`，校验失败或中断时脚本自动清理暂存目录，保持已有备份与生产库完好无损。排查 `~/Library/Logs/dalton-pg-basebackup-detail.log` 修正原因后重跑即可。

---

## 3. 验证首份增量物理备份与隔离临时容器恢复演练

1. **执行一次增量物理备份**：
   ```bash
   bash scripts/dalton/ops/prod/pg_incremental_backup.sh --incremental --tag init-check
   ```
   **预期输出**：
   ```text
   2026-11-30 10:12:04 ok  128.4M /Volumes/EveSSD/Dalton/backups/pg-base/incr-20261130-151000Z-init-check id=incr-20261130-151000Z-init-check kind=incremental tag=init-check verified=true
   ```
   耗时显著低于全量备份（通常为数秒至数分钟）。

2. **在隔离目录与独立临时容器内执行恢复演练**：
   ```bash
   bash scripts/dalton/ops/prod/pg_incremental_restore.sh --cleanup
   ```
   **预期输出**：
   - 脚本自动在 `/Volumes/EveSSD/Dalton/backups/pg-restore/` 下新建唯一子目录，并先校验可用空间 ≥ 备份链总大小 × 1.2
   - 打印合成链 `Restore OK: target=incr-... chain=full-... -> incr-...`
   - 临时容器启动并完成 WAL 恢复后，打印主要 `public` 表（含 `alembic_version`、`alembic_version_dalton` 及按体积排序的核心业务表）行数
   - 演练结束后 `--cleanup` 自动删除本次创建的临时容器、临时卷（如有）及合成子目录，并逐项打印删除核验结果（`removed`）
   - 生产容器 `dalton-langalpha-postgres-1`、数据卷 `langalpha-postgresql-data` 及其挂载源路径均受隔离保护

**失败回退**：如需保留临时容器以便手动执行 SQL 核查，去掉 `--cleanup` 运行；核查完毕后直接执行脚本末尾打印的 `Cleanup: ...` 命令清理本次创建的容器、卷与合成目录。

---

## 4. 安装并加载 launchd 定时任务（每天 04:30 美东）

1. **由模板生成 plist（与 `com.dalton.pg-backup` 03:00 和 `com.dalton.db-offsite` 03:40 错开）**：
   ```bash
   REPO_DIR="$HOME/Projects/dalton-langalpha"
   LOG_DIR="$HOME/Library/Logs"
   sed \
     -e "s|__REPO__|${REPO_DIR}|g" \
     -e "s|__HOME__|${HOME}|g" \
     -e "s|__LOG_DIR__|${LOG_DIR}|g" \
     "${REPO_DIR}/scripts/dalton/ops/prod/launchd/com.dalton.pg-basebackup.plist.template" \
     > ~/Library/LaunchAgents/com.dalton.pg-basebackup.plist
   plutil -lint ~/Library/LaunchAgents/com.dalton.pg-basebackup.plist
   ```
   **预期输出**：`~/Library/LaunchAgents/com.dalton.pg-basebackup.plist: OK`。

2. **加载并验证定时任务**：
   ```bash
   launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/com.dalton.pg-basebackup.plist
   launchctl print "gui/$(id -u)/com.dalton.pg-basebackup" | head -n 20
   ```
   **预期输出**：命令返回退出码 0，显示已加载的 `com.dalton.pg-basebackup`。

3. **确认运维状态导出已纳入 `ops-pg-basebackup`**：
   ```bash
   .venv/bin/python scripts/dalton/ops/prod/export_ops_status.py --print-json | \
     .venv/bin/python -c 'import json,sys; d=json.load(sys.stdin); print(json.dumps([j for j in d["jobs"] if j["key"]=="ops-pg-basebackup"], ensure_ascii=False, indent=2))'
   ```
   **预期输出**：`status` 为 `"on"`，`latest_full` 与 `latest_incremental` 均包含时间、大小和 `"verified": true`，`stale_reasons` 为空列表 `[]`。

**失败回退（停用定时任务）**：
```bash
launchctl bootout "gui/$(id -u)/com.dalton.pg-basebackup"
rm -f ~/Library/LaunchAgents/com.dalton.pg-basebackup.plist
```

---

## 5. 日常部署前手动增量备份

每次部署前，由运维手动执行一次带 `deploy` 标签的增量物理备份（通常几分钟内完成）：

```bash
cd ~/Projects/dalton-langalpha
bash scripts/dalton/ops/prod/pg_incremental_backup.sh --incremental --tag deploy
```

确认输出末行显示 `ok` 且 `verified=true` 后继续后续部署操作。

---

## 6. 现有 `pg_dump` 并行运行与切换节奏

- **当前阶段**：保留现有每日 `com.dalton.pg-backup`（`03:00` 逻辑备份）与 `deploy_main.sh` 原流程，与新增量物理备份并行运行。
- **切换条件**：在生产环境完成一次真实恢复演练验证，并且增量物理备份连续 **2 周**每天校验通过、零超期告警后，进入下一阶段：
  1. 将 `com.dalton.pg-backup`（逻辑 `pg_dump`）调整为每周运行一次作为跨大版本逻辑兜底；
  2. 将 `deploy_main.sh` 的部署前备份切换为调用 `pg_incremental_backup.sh --incremental --tag deploy`。
