# Everflow 生产 PostgreSQL 18 增量物理备份启用手册

本手册用于在 Everflow 生产 Mac（PostgreSQL 18.6 容器 `dalton-langalpha-postgres-1`，镜像 `dalton-postgres:18-pgvector`，数据卷 `langalpha-postgresql-data`）上启用每周全量 + 每天增量的物理备份。

> **能力定位**：增量物理备份**仅包含 PostgreSQL 数据库**，用于部署前快速还原点与快速数据库恢复；**整机灾难恢复**以现有的「数据库 + 对象存储」一致性备份集为准（每日 `03:00` 照常运行）。

架构特点：
- **容器模式 + Colima 外置盘直挂**：在 D11 停机窗口内为 Colima 配置 `/Volumes/EveSSD/Dalton/backups` 可写挂载后，备份与恢复均在工具容器中运行（`pg_basebackup` 加入 `dalton-langalpha-postgres-1` 容器网络经回环 `127.0.0.1:5432` 拉取并直接写入挂载的外置盘目录，恢复容器直接绑定挂载外置盘合成目录），无需宿主机 PostgreSQL 客户端，也无需向容器卷复制数据。
- **PostgreSQL 18 原生增量基础备份**：开启 `summarize_wal = on`、`wal_summary_keep_time = '14d'`、`archive_mode = off`；每份备份用 `pg_basebackup -Fp -X stream` 自带备份期间 WAL，全量可直接恢复，增量经 `pg_combinebackup` 与所属全量链合成后恢复到该份备份完成时刻。
- **强制安全边界**：
  - 备份目录固定为 `/Volumes/EveSSD/Dalton/backups/pg-base`，隔离恢复根目录固定为 `/Volumes/EveSSD/Dalton/backups/pg-restore`；
  - 生产入口每次运行均先将路径解析为绝对真实路径并强制核验 `/Volumes/EveSSD` 已挂载且备份根、`.staging` 与恢复根处于同一外置盘设备；
  - 备份前核验 `pg_tablespace` 仅含 `pg_default` / `pg_global`，备份前后核对 `system_identifier` 一致，经 `pg_verifybackup` 校验通过并记录 `manifest_sha256` 摘要后原子发布；
  - 全量保留 **2 份**（约两周），每份增量保留至其所属全量被清理为止；每次备份先执行过期清理（仅删除整条明确过期且依赖完整的旧链，元数据缺失或损坏时保护所在链的父增量与全量并告警），再按「本次备份预估大小 × 1.2」检查剩余空间（全量按上一份全量估、增量按上一份增量估、无历史时按数据库大小估）。
- **并行与平滑切换**：现有每日 `pg_dump`（`com.dalton.pg-backup`，每天 `03:00`）与 `deploy_main.sh` 保持原样并行运行，待恢复演练通过且连续 2 周增量稳定后，再于后续轮次将每日 `pg_dump` 调整为每周一次并接入 `deploy_main.sh`。

---

## 0. D11 停机窗口：为 Colima 增加外置盘备份目录可写挂载

> 本步骤需要执行一次 `colima restart`，安排在 **D11 停机窗口** 内完成；此后所有备份配置与日常运行均保持数据库在线零停机。

1. **确认外置盘已挂载、核对既有备份与增量物理备份合计空间，并创建目录**：
   ```bash
   df -h /Volumes/EveSSD
   du -sh /Volumes/EveSSD/Dalton/backups/* 2>/dev/null || true
   mkdir -p /Volumes/EveSSD/Dalton/backups/pg-base /Volumes/EveSSD/Dalton/backups/pg-restore
   ```
   **空间估算（含外置盘上现有每日 `pg_dump`）**：
   - **增量物理备份（`pg-base/`，保留 2 份全量及所属增量）**：以当前约 32 GB 生产库估算，2 份全量约占 **64 GB**；每周执行第 3 份全量期间（发布后立即清理最旧 1 份全量）叠加 1.2× 空间预检峰值约需 **39 GB** 临时余量；两周增量与部署前 `deploy` 标签约 **5–15 GB**；执行恢复演练时 `pg-restore/` 临时占用约 **35–40 GB**（演练带 `--cleanup` 即刻回收）。`pg-base/` 稳态约 **75–85 GB**、周全量峰值约 **110–120 GB**。
   - **现有每日 `pg_dump` 一致性备份集（`pg/`、`sets/` 与对象存储镜像池，每日 `03:00` 照常运行）**：32 GB 库单份压缩 `-Fc` 逻辑备份约 **6–10 GB**，按现行默认保留（14 份每日 + 8 份每周 + 5 份部署 + 对象存储镜像池）合计通常占用 **150–280 GB**（以上方 `du -sh` 实测为准）。
   - **合计建议**：在既有 `pg_dump` 备份集占用的基础上，确保 `/Volumes/EveSSD` 当前仍保留 **≥ 120–150 GB 可用空间**（后续将 `com.dalton.pg-backup` 调整为每周一次后，整盘占用将显著下降）。每次增量备份均先清理已过期的完整旧链，再按「本次预估大小 × 1.2」核验空间。

2. **备份当前 Colima 配置，并用 `$HOME` 展开的绝对路径为 `mounts` 追加外置盘可写挂载（保留已有挂载条目）**：
   ```bash
   cd ~/Projects/dalton-langalpha
   cp ~/.colima/default/colima.yaml ~/.colima/default/colima.yaml.bak-d11
   .venv/bin/python -c '
   import os, pathlib, yaml
   cfg_path = pathlib.Path(os.environ["HOME"]) / ".colima/default/colima.yaml"
   data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
   mounts = list(data.get("mounts") or [])
   home_abs = str(pathlib.Path(os.environ["HOME"]).resolve())
   target_abs = "/Volumes/EveSSD/Dalton/backups"
   if not mounts:
       mounts.append({"location": home_abs, "writable": True})
   if not any(isinstance(m, dict) and m.get("location") == target_abs for m in mounts):
       mounts.append({"location": target_abs, "writable": True})
   data["mounts"] = mounts
   cfg_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
   '
   ```
   写入后，`~/.colima/default/colima.yaml` 中的 `mounts:` 形如（家目录为展开后的实际绝对路径，保留原有条目）：
   ```yaml
   mounts:
     - location: /Users/everflow
       writable: true
     - location: /Volumes/EveSSD/Dalton/backups
       writable: true
   ```

3. **重启前先校验 `colima.yaml` 的 YAML 结构与 `mounts` 列表**：
   ```bash
   cd ~/Projects/dalton-langalpha
   .venv/bin/python -c '
   import os, pathlib, yaml
   cfg_path = pathlib.Path(os.environ["HOME"]) / ".colima/default/colima.yaml"
   data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
   mounts = data.get("mounts")
   assert isinstance(mounts, list) and mounts, f"mounts invalid: {mounts!r}"
   for item in mounts:
       loc = item.get("location") if isinstance(item, dict) else None
       assert isinstance(loc, str) and loc.startswith("/"), f"location must be absolute path string: {item!r}"
   assert any(m["location"] == "/Volumes/EveSSD/Dalton/backups" and m.get("writable") is True for m in mounts)
   print("colima.yaml mounts OK:", mounts)
   '
   ```
   **预期输出**：打印 `colima.yaml mounts OK:` 及完整绝对路径列表（确保每个 `location` 均为以 `/` 开头的非空字符串，避免裸 `~` 被 YAML 解析为空值导致重启失败）。

4. **在停机窗口内重启 Colima 并核对容器与挂载可见**：
   ```bash
   colima restart
   docker ps --format 'table {{.Names}}\t{{.Status}}'
   docker run --rm \
     -v /Volumes/EveSSD/Dalton/backups:/probe:ro \
     dalton-postgres:18-pgvector \
     ls -ld /probe/pg-base /probe/pg-restore
   ```
   **预期输出**：
   - `dalton-langalpha-postgres-1` 等核心服务容器全部处于 `Up` 状态；
   - `ls -ld` 正常列出 `/probe/pg-base` 与 `/probe/pg-restore` 两个目录。

5. **核对容器内可写（使用当前运维用户 `uid:gid`）**：
   ```bash
   docker run --rm --user "$(id -u):$(id -g)" \
     -v /Volumes/EveSSD/Dalton/backups/pg-base:/probe \
     --entrypoint sh dalton-postgres:18-pgvector \
     -c 'touch /probe/.colima-mount-check && rm -f /probe/.colima-mount-check && echo mount_rw_ok'
   ```
   **预期输出**：`mount_rw_ok`。

6. **关于容器网络内的复制权限**：
   - 生产备份工具容器通过 `--network container:dalton-langalpha-postgres-1` 经容器回环 `127.0.0.1:5432` 执行 `pg_basebackup`，直接使用官方 PostgreSQL 18 镜像内置的本地复制认证规则，无需修改 `$PGDATA/pg_hba.conf`。
   - 若定制镜像的 `pg_hba.conf` 收紧了容器内复制规则，只需按对应 compose 网络网段添加一条限定给 `postgres` 的 `replication` 规则并执行 `SELECT pg_reload_conf();`（回退时删除该行并再次执行 `SELECT pg_reload_conf();`）。

**失败回退（恢复 Colima 原挂载配置）**：
```bash
mv ~/.colima/default/colima.yaml.bak-d11 ~/.colima/default/colima.yaml
colima restart
docker ps --format 'table {{.Names}}\t{{.Status}}'
```

---

## 1. 在线开启 `summarize_wal` 并确认 WAL 摘要非空（零停机）

1. **确认当前数据库版本与参数**：
   ```bash
   docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -c \
     "SELECT version(); SHOW wal_level; SHOW archive_mode; SHOW summarize_wal; SHOW wal_summary_keep_time;"
   ```
   **预期输出**：`PostgreSQL 18.x`、`wal_level=replica`、`archive_mode=off`。

2. **在线开启 `summarize_wal` 与 14 天保留窗口（每条 `ALTER SYSTEM` 单独一个 `-c`）**：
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

3. **确认参数已生效且 `pg_available_wal_summaries()` 非空（执行首份全量前的前置条件）**：
   ```bash
   docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -c \
     "SHOW summarize_wal; SHOW wal_summary_keep_time; SHOW archive_mode;"
   docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -c \
     "SELECT count(*) AS summary_count, min(start_lsn), max(end_lsn) FROM pg_available_wal_summaries();"
   ```
   若刚刚开启后 `summary_count` 暂为 `0`，可执行一次轻量 WAL 切换触发 `walsummarizer` 产出首条摘要，等待数秒后再次查询直至 `summary_count >= 1`：
   ```bash
   docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -c "SELECT pg_switch_wal();"
   sleep 5
   docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres -c \
     "SELECT count(*) AS summary_count, min(start_lsn), max(end_lsn) FROM pg_available_wal_summaries();"
   ```
   **预期输出**：`summarize_wal=on`、`wal_summary_keep_time=14d`、`archive_mode=off`，且 `summary_count >= 1`、`min(start_lsn)` 与 `max(end_lsn)` 均返回有效 LSN。

**失败回退**：
```bash
docker exec dalton-langalpha-postgres-1 psql -U postgres -d postgres \
  -c "ALTER SYSTEM RESET summarize_wal" \
  -c "ALTER SYSTEM RESET wal_summary_keep_time" \
  -c "SELECT pg_reload_conf()"
```
执行后立即恢复默认关闭状态，运行中业务照常服务。

---

## 2. 执行首份全量物理备份

确认第 1 步 `pg_available_wal_summaries()` 已返回 `summary_count >= 1` 后，执行首份全量备份：

```bash
cd ~/Projects/dalton-langalpha
bash scripts/dalton/ops/prod/pg_incremental_backup.sh --full --tag init
```

**预期输出**（终端末行输出与 `backup.sh` 风格一致的一行总结）：
```text
2026-11-30 10:05:12 ok  32.1G /Volumes/EveSSD/Dalton/backups/pg-base/full-20261130-150000Z-init id=full-20261130-150000Z-init kind=full tag=init verified=true
```

核对元数据与状态文件已落盘：
```bash
cat /Volumes/EveSSD/Dalton/backups/pg-base/status.json
ls -la /Volumes/EveSSD/Dalton/backups/pg-base/meta/
```
**预期输出**：`status.json` 中 `last_run_ok` 为 `true`，`latest_full.verified` 为 `true`，且元数据包含 `system_identifier` 与 `manifest_sha256`。

**失败回退**：备份先写入 `/Volumes/EveSSD/Dalton/backups/pg-base/.staging/`，校验失败或中断时脚本自动清理暂存目录，保持已有备份与生产库完好。排查详细错误日志（默认 `~/Library/Logs/dalton-pg-basebackup-detail.log`，可通过环境变量 `DALTON_PG_BASEBACKUP_DETAIL_LOG` 覆写）修正后重跑即可。

---

## 3. 验证首份增量物理备份与绑定挂载恢复演练

1. **执行一次增量物理备份**：
   ```bash
   bash scripts/dalton/ops/prod/pg_incremental_backup.sh --incremental --tag init-check
   ```
   **预期输出**：
   ```text
   2026-11-30 10:12:04 ok  128.4M /Volumes/EveSSD/Dalton/backups/pg-base/incr-20261130-151000Z-init-check id=incr-20261130-151000Z-init-check kind=incremental tag=init-check verified=true
   ```
   耗时显著低于全量备份（通常为数秒至数分钟）。

2. **在隔离目录与独立临时容器内执行恢复演练（绑定挂载直启）**：
   ```bash
   bash scripts/dalton/ops/prod/pg_incremental_restore.sh --cleanup
   ```
   **预期输出**：
   - 脚本先完成全部只读安全校验（同盘设备号、本机全部运行中 PostgreSQL 容器挂载保护、整链 `manifest_sha256` 校验、可用空间 ≥ 链总大小 × 1.2），通过后在 `/Volumes/EveSSD/Dalton/backups/pg-restore/` 下新建唯一子目录
   - 临时容器直接绑定挂载外置盘上的合成目录启动并完成 WAL 恢复，打印 `Restore OK: target=incr-... chain=full-... -> incr-...` 与主要 `public` 表行数
   - `--cleanup` 自动执行 `docker rm -f -v` 删除本次临时容器及匿名卷，并删除本次合成子目录，逐项打印 `removed`

**失败回退**：如需保留临时容器手动执行 SQL 核查，去掉 `--cleanup` 运行；核查完毕后直接执行脚本末尾打印的 `Cleanup: ...` 命令清理本次创建的容器与合成目录。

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
